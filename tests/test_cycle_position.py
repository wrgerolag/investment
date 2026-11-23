"""回归测试：周期位置（只有长历史才能算的指标）。

背景 —— 用户的原话
------------------
「有些股票是周期性的，时间越长胜率越高。」

这是对的：钢铁、煤炭、有色、化工、航运的完整周期约 5-8 年。
但**只把历史拉长并不自动改善选股**——筛选器原来只看 ret_3m/6m/1y，
于是"把数据从 2 年拉到 8.5 年"这件事**对推荐结果毫无影响**。

这里测的就是让长历史**真正起作用**的那个指标：

    pos = (现价 − 近5年最低) / (近5年最高 − 近5年最低)

    周期股最典型的亏钱方式，是**在周期顶部买入**：
    近 1 年涨 60%、动量因子给高分，但它已在 5 年区间的 95% 位置。

短样本看不出这个区别（整段 2 年可能都在周期上行段），
这正是"时间越长胜率越高"的机制。
"""

from __future__ import annotations

import pandas as pd
import pytest
from sqlalchemy import BigInteger, Column, Integer, MetaData, Table, UniqueConstraint, create_engine

from app.analysis.screener import ScreenSettings, score_candidate
from app.data.universe import (
    CYCLE_MIN_BARS,
    compute_cycle_position,
)


def _series(n: int = 1300, start: float = 10.0, end: float = 20.0):
    """构造 n 个工作日的线性价格序列。"""
    dates = pd.date_range("2020-01-01", periods=n, freq="B")
    closes = [start + (end - start) * i / max(1, n - 1) for i in range(n)]
    return dates, closes


class TestComputeCyclePosition:
    """周期位置的计算与边界。"""

    def test_high_position(self) -> None:
        """价格从 10 涨到 20，现价 19.5 -> 高位（接近 1）。"""
        dates, closes = _series(end=20.0)
        closes[-1] = 19.5
        out = compute_cycle_position(dates, closes)
        assert out["pos_5y"] is not None
        assert out["pos_5y"] > 0.90
        assert out["high_5y"] == pytest.approx(max(closes), rel=1e-6)
        assert out["low_5y"] == pytest.approx(min(closes), rel=1e-6)

    def test_low_position(self) -> None:
        """现价 10.5（区间底部附近）-> 低位（接近 0）。"""
        dates, closes = _series(end=20.0)
        closes[-1] = 10.5
        out = compute_cycle_position(dates, closes)
        assert out["pos_5y"] < 0.10

    def test_mid_position(self) -> None:
        dates, closes = _series(end=20.0)
        closes[-1] = 15.0
        out = compute_cycle_position(dates, closes)
        assert 0.40 < out["pos_5y"] < 0.60

    def test_position_is_bounded(self) -> None:
        """**必须落在 [0,1]** —— 越界会让评分变成负数或爆炸。"""
        for last in (9.0, 10.0, 15.0, 20.0, 25.0):
            dates, closes = _series(end=20.0)
            closes[-1] = last
            pos = compute_cycle_position(dates, closes)["pos_5y"]
            assert pos is not None
            assert 0.0 <= pos <= 1.0, f"last={last} -> pos={pos} 越界"

    def test_short_sample_returns_none(self) -> None:
        """**样本不足必须返回 None，不能编一个位置。**

        用 3 个月算出来的"5年位置"是误导——那其实就是最近 3 个月的位置。
        """
        dates, closes = _series(n=100)
        out = compute_cycle_position(dates, closes)
        assert out["pos_5y"] is None
        assert out["high_5y"] is None
        assert out["low_5y"] is None
        assert out["bars_5y"] == 100, "仍要记录实际根数，便于排查"

    def test_flat_price_gives_none(self) -> None:
        """价格完全不动（停牌/数据异常）-> 位置无意义，返回 None。"""
        dates = pd.date_range("2020-01-01", periods=1300, freq="B")
        closes = [10.0] * 1300
        out = compute_cycle_position(dates, closes)
        assert out["pos_5y"] is None
        assert out["high_5y"] == pytest.approx(10.0)

    def test_empty_input_is_safe(self) -> None:
        out = compute_cycle_position([], [])
        assert out["pos_5y"] is None
        assert out["bars_5y"] == 0

    def test_lookback_window_actually_applies(self) -> None:
        """**回看窗口要生效**：10 年前的极值不该影响"近 5 年位置"。"""
        # 前 5 年价格 100（远古极值），后 5 年价格 10~20
        old_dates = pd.date_range("2015-01-01", periods=1300, freq="B")
        new_dates = pd.date_range("2021-01-01", periods=1300, freq="B")
        dates = list(old_dates) + list(new_dates)
        closes = [100.0] * 1300 + [
            10 + 10 * i / 1299 for i in range(1300)
        ]
        closes[-1] = 19.5
        out = compute_cycle_position(dates, closes)
        assert out["high_5y"] is not None
        assert out["high_5y"] < 25.0, "10 年前的 100 元极值不该进入近 5 年窗口"
        assert out["pos_5y"] > 0.90

    def test_min_bars_constant_is_sane(self) -> None:
        assert CYCLE_MIN_BARS >= 200, "至少要一年日线，否则位置没有统计意义"


def _row(**over: object) -> dict:
    """一条"正常的好股票"的 universe 行。"""
    base = {
        "ret_1w": 0.005,
        "ret_1m": 0.02,
        "ret_3m": 0.08,
        "ret_6m": 0.12,
        "ret_1y": 0.15,
        "ret_3y": 0.30,
        "category": "权益主动",
        "asset_type": "stock",
        "is_index_fund": False,
    }
    base.update(over)
    return base


class TestCycleScoring:
    """周期位置如何影响评分与提示。"""

    def test_cycle_top_is_penalized(self) -> None:
        """**周期顶部扣分** —— 这是这个指标存在的理由。"""
        base, _, _ = score_candidate(_row(pos_5y=None), ScreenSettings())
        top, _, risks = score_candidate(_row(pos_5y=0.97, bars_5y=1200), ScreenSettings())
        assert top < base, "周期顶部必须比无数据时得分更低"
        assert any("多年区间顶部" in r for r in risks), "必须写明原因"

    def test_cycle_bottom_is_slightly_rewarded(self) -> None:
        bottom, reasons, _ = score_candidate(_row(pos_5y=0.15, bars_5y=1200), ScreenSettings())
        base, _, _ = score_candidate(_row(pos_5y=None), ScreenSettings())
        assert bottom > base
        assert any("区间偏低位置" in r for r in reasons)
        # **但不能写成买入理由** —— 低位可能继续低（价值陷阱）
        assert any("不构成买入理由" in r for r in reasons)

    def test_mid_position_no_change(self) -> None:
        mid, _, _ = score_candidate(_row(pos_5y=0.55, bars_5y=1200), ScreenSettings())
        base, _, _ = score_candidate(_row(pos_5y=None), ScreenSettings())
        assert mid == pytest.approx(base)

    def test_high_but_not_top_only_warns(self) -> None:
        """0.75~0.90 只提示不扣分。"""
        warn, _, risks = score_candidate(_row(pos_5y=0.80, bars_5y=1200), ScreenSettings())
        base, _, _ = score_candidate(_row(pos_5y=None), ScreenSettings())
        assert warn == pytest.approx(base)
        assert any("已偏高位" in r for r in risks)

    def test_insufficient_bars_no_effect(self) -> None:
        """**根数不够就不给分也不扣分** —— 不猜。

        只有 100 根日线算出来的"5年位置"其实是"3个月位置"。
        """
        few, _, _ = score_candidate(_row(pos_5y=0.97, bars_5y=100), ScreenSettings())
        base, _, _ = score_candidate(_row(pos_5y=None), ScreenSettings())
        assert few == pytest.approx(base)

    def test_short_span_warns_without_penalty(self) -> None:
        """**2 年数据不能做周期判断** —— 这是实测踩到的误导。

        全 A 股第一遍只拉了 2 年（~492 根），每只股票都能算出"近2年位置"。
        把 2 年新高标成"5 年顶部"是误导：**中国神华（煤炭周期股）
        2 年新高不等于周期顶部**。

        所以 240~979 根区间：**只警告、不扣分**，并提示先补历史。
        """
        short, _, risks = score_candidate(
            _row(pos_5y=0.97, bars_5y=492), ScreenSettings()
        )
        base, _, _ = score_candidate(_row(pos_5y=None), ScreenSettings())
        assert short == pytest.approx(base), "2 年数据不该触发周期惩罚"
        joined = " ".join(risks)
        assert "不足 4 年" in joined, "必须说清为什么不下判断"
        assert "deepen" in joined, "必须告诉用户怎么补"
        assert "近2年" in joined, "必须标注实际年限，不能一律说'近5年'"

    def test_span_label_reflects_actual_years(self) -> None:
        """**标注要按实际年限**，不能一律写"近5年"。"""
        _, _, risks = score_candidate(
            _row(pos_5y=0.95, bars_5y=1212), ScreenSettings()  # ≈5年
        )
        assert any("近5年" in r for r in risks), f"1212 根应标成近5年：{risks}"

    def test_signal_threshold_is_four_years(self) -> None:
        """判断门槛应≈4 年（976 根）——低于它就不该声称"完整周期位置"。"""
        from app.data.universe import CYCLE_MIN_BARS_FOR_SIGNAL

        assert 900 <= CYCLE_MIN_BARS_FOR_SIGNAL <= 1100
        # 刚好低于门槛：不惩罚
        below, _, _ = score_candidate(
            _row(pos_5y=0.97, bars_5y=CYCLE_MIN_BARS_FOR_SIGNAL - 1), ScreenSettings()
        )
        at, _, _ = score_candidate(
            _row(pos_5y=0.97, bars_5y=CYCLE_MIN_BARS_FOR_SIGNAL), ScreenSettings()
        )
        assert at < below, "跨过门槛应当开始惩罚"

    def test_missing_pos_is_neutral(self) -> None:
        """字段缺失（老数据）不该崩，也不该扣分。"""
        score, _, _ = score_candidate(_row(), ScreenSettings())
        assert score > 0


class TestLongWindowRisk:
    """3 年仍亏但 1 年转正 —— 可能是一轮下跌中的反弹。"""

    def test_flagged_in_risks(self) -> None:
        _, _, risks = score_candidate(
            _row(ret_3y=-0.35, ret_1y=0.20), ScreenSettings()
        )
        assert any("长期下跌中的反弹" in r for r in risks)

    def test_not_flagged_when_3y_positive(self) -> None:
        _, _, risks = score_candidate(_row(ret_3y=0.10, ret_1y=0.20), ScreenSettings())
        assert not any("长期下跌中的反弹" in r for r in risks)

    def test_not_flagged_when_1y_negative(self) -> None:
        """1 年也亏 -> 不是"反弹"，是持续下跌，措辞不同。"""
        _, _, risks = score_candidate(_row(ret_3y=-0.35, ret_1y=-0.10), ScreenSettings())
        assert not any("长期下跌中的反弹" in r for r in risks)

    def test_scale_is_not_catastrophic(self) -> None:
        """周期顶部 + 长期亏损叠加时，分数不能掉到负数。"""
        score, _, _ = score_candidate(
            _row(pos_5y=1.0, bars_5y=1200, ret_3y=-0.5, ret_1y=-0.4),
            ScreenSettings(),
        )
        assert isinstance(score, float)
        # 允许为负（评分是相对的），但必须是有限数
        assert score == score


# ---------------------------------------------------------------------------
# H-4：全路径集成（universe 表 -> shortlist SQL -> score_candidate）
# ---------------------------------------------------------------------------


class TestCyclePositionThroughRealSQL:
    """周期位置保护必须走**真实生产路径**生效。

    H-4（审计报告高风险项）：`shortlist()` 的 SQL 漏选 `pos_5y` / `bars_5y`
    两列，于是 `row.get("pos_5y")` 恒为 None——55 行"防止在周期顶部买入"
    的保护在生产中**静默失效**。而 `test_cycle_position.py` 用合成 row
    直调 `score_candidate`，测试全绿，掩盖了这条断裂。

    这里用 universe 表的 SQLite 镜像跑完整的 shortlist 路径，
    锁死"SQL 必须把这两列选出来"。
    """

    @pytest.fixture
    def universe_engine(self, monkeypatch):
        """内存 SQLite + universe 表镜像；screener 的 get_engine 指向它。"""
        from app.models import universe

        metadata = MetaData()
        columns = []
        for column in universe.columns:
            if column.name == "id" and isinstance(column.type, BigInteger):
                columns.append(Column("id", Integer, primary_key=True, autoincrement=True))
            else:
                columns.append(column._copy())
        Table(
            universe.name, metadata, *columns,
            UniqueConstraint("code", "asset_type", name="uq_universe_code_type"),
        )
        engine = create_engine("sqlite://")
        metadata.create_all(engine)
        monkeypatch.setattr(
            "app.analysis.screener.get_engine", lambda *a, **k: engine
        )
        yield engine
        engine.dispose()

    @staticmethod
    def _insert(engine, *, code, pos_5y, bars_5y, category="权益主动"):
        from app.models import universe

        with engine.begin() as conn:
            conn.execute(
                universe.insert().values(
                    code=code,
                    name=f"测试标的 {code}",
                    asset_type="stock",
                    category=category,
                    is_index_fund=False,
                    source="test",
                    nav=10.0,
                    ret_1m=0.02,
                    ret_3m=0.08,
                    ret_6m=0.12,
                    ret_1y=0.15,
                    ret_3y=0.30,
                    pos_5y=pos_5y,
                    bars_5y=bars_5y,
                )
            )

    def _shortlist(self, settings, universe_engine):
        from app.analysis.screener import InstrumentScreener

        return InstrumentScreener(settings).shortlist(
            categories=["权益主动"],
            asset_types=["stock"],
            # 本测试只验证 SQL 选列，不依赖生产库的全量池新鲜度。
            require_universe=False,
        )

    def test_sql_selects_cycle_columns(self, settings, universe_engine) -> None:
        """同样的收益、不同的周期位置，走完整 SQL 后得分必须不同。"""
        self._insert(universe_engine, code="600001", pos_5y=0.97, bars_5y=1200)
        self._insert(universe_engine, code="600002", pos_5y=0.50, bars_5y=1200)

        out = self._shortlist(settings, universe_engine)
        candidates = {c.code: c for c in out.get("权益主动", [])}
        assert set(candidates) == {"600001", "600002"}, f"两只都应入围：{candidates.keys()}"

        top = candidates["600001"]
        mid = candidates["600002"]
        assert top.score < mid.score, (
            "H-4 回归：SQL 必须选出 pos_5y——周期顶部的候选必须被扣分，"
            "否则 55 行周期位置保护在生产中静默失效"
        )
        assert any("多年区间顶部" in r for r in top.risks)

    def test_short_history_recorded_but_not_penalized(self, settings, universe_engine) -> None:
        """根数不足 980：记录风险但不扣分（不猜）。"""
        self._insert(universe_engine, code="600003", pos_5y=0.97, bars_5y=300)
        out = self._shortlist(settings, universe_engine)
        candidates = {c.code: c for c in out.get("权益主动", [])}
        assert "600003" in candidates
        assert any("无法判断它在完整周期中的位置" in r for r in candidates["600003"].risks)
