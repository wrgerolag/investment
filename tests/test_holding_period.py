"""回归测试：持仓**最短持有期（锁定期）**。

背景（真实的功能性缺陷）
------------------------
场外基金里有很大一类是**持有期基金**，名称里直接写着锁定期。
用户持仓 `018846 华泰保兴尊睿**6个月持有**债券发起A` 就是这类，锁 6 个月。

项目原来**完全没有建模锁定期**，会导出两类错误建议：
  1. 让用户在锁定期内「减仓」——**实际根本不能赎回**，方案不可执行；
  2. 资金被锁住导致无法给其他机会加仓，程序却不知道为什么，
     于是反复建议加仓一个已经满仓且卖不掉的品种。

同时它还是**赎回费的判断依据**（持有期不足费率更高）。
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from app.analysis.holding_period import lock_days_for, parse_holding_period
from app.schemas import PositionView


class TestParseHoldingPeriod:
    """从基金名称解析锁定期——**只认显式表述，不猜**。"""

    @pytest.mark.parametrize(
        "name,expected",
        [
            ("华泰保兴尊睿6个月持有债券发起A", 180),
            ("某某三年持有期混合A", 1095),
            ("某某一年定开债券A", 365),
            ("某某90天滚动持有中短债A", 90),
            ("某某六个月持有混合", 180),
            ("某某18个月封闭债", 540),
            ("某某两年持有混合", 730),
            ("某某3个月定开债", 90),
        ],
    )
    def test_recognises_lock_words(self, name: str, expected: int) -> None:
        assert parse_holding_period(name) == expected

    @pytest.mark.parametrize(
        "name",
        [
            "易方达沪深300ETF联接A",
            "广发双债添利债券E",
            "南方标普红利低波50ETF联接A",
            "景顺长城优质成长股票A",
            "易方达上证科创50联接C",
        ],
    )
    def test_open_fund_has_no_lock(self, name: str) -> None:
        """普通开放式基金随时可赎回——**不能误判为锁定**。"""
        assert parse_holding_period(name) == 0

    def test_none_and_empty_are_safe(self) -> None:
        assert parse_holding_period(None) == 0
        assert parse_holding_period("") == 0

    def test_full_width_parentheses_ok(self) -> None:
        """全角括号不能影响解析（真实名称里很常见）。"""
        assert parse_holding_period("某某基金（6个月持有）A") == 180

    def test_explicit_setting_wins(self) -> None:
        """显式设置优先于名称推断。"""
        assert lock_days_for("华泰保兴尊睿6个月持有债券发起A", explicit=365) == 365
        assert lock_days_for("华泰保兴尊睿6个月持有债券发起A", explicit=0) == 180
        assert lock_days_for("易方达沪深300ETF联接A", explicit=90) == 90

    def test_no_runaway_on_absurd_number(self) -> None:
        """名称里的怪数字要有上限，不能算出几万天。"""
        assert parse_holding_period("某某99年持有混合") <= 5 * 365
        assert parse_holding_period("某某9999天持有债") <= 3650


class TestPositionLock:
    """PositionView 的锁定期判定。"""

    @staticmethod
    def _view(buy_date: date | None, days: int) -> PositionView:
        return PositionView(
            code="018846",
            name="华泰保兴尊睿6个月持有债券发起A",
            asset_type="fund",
            shares=10000.0,
            cost_price=1.2,
            buy_date=buy_date,
            min_holding_days=days,
        )

    def test_locked_within_period(self) -> None:
        bought = date.today() - timedelta(days=30)
        view = self._view(bought, 180)
        assert view.is_locked() is True
        assert view.locked is True
        assert view.days_until_unlock() == pytest.approx(150, abs=1)
        assert "锁定期内" in view.lock_note

    def test_unlocked_after_period(self) -> None:
        bought = date.today() - timedelta(days=200)
        view = self._view(bought, 180)
        assert view.is_locked() is False
        assert view.days_until_unlock() == 0
        assert "已过锁定期" in view.lock_note

    def test_boundary_exactly_at_unlock(self) -> None:
        """恰好满 N 天即为可赎回（闭区间，与赎回费的免费天口径一致）。"""
        bought = date.today() - timedelta(days=180)
        view = self._view(bought, 180)
        assert view.is_locked() is False

    def test_no_buy_date_is_unknown_not_unlocked(self) -> None:
        """**缺建仓日 = 未知，不是已解锁**。

        这是最容易写错的地方：`is_locked()` 返回 False（保守地不阻止），
        但说明文字必须讲清楚"不知道到期没有"，否则用户会以为随时能卖。
        """
        view = self._view(None, 180)
        assert view.is_locked() is False, "缺建仓日不应断言为锁定"
        assert "未记录建仓日" in view.lock_note, "必须说明是未知"
        assert view.redemption_date() is None

    def test_no_lock_no_note(self) -> None:
        view = PositionView(
            code="110020", name="易方达沪深300ETF联接A", asset_type="fund",
            buy_date=date.today(), min_holding_days=0,
        )
        assert view.is_locked() is False
        assert view.lock_note == "", "无锁定期不该产生说明"

    def test_lock_word_without_days_is_unknown_not_silent(self) -> None:
        """L-13：名称含锁定词但解析不出天数 -> 必须提示，不能静默当无锁。"""
        view = PositionView(
            code="000001", name="某某持有混合", asset_type="fund", min_holding_days=0
        )
        assert view.is_locked() is False, "未知不等于锁定，仍不阻止卖出"
        assert "未能解析出天数" in view.lock_note
        assert "holdings lock" in view.lock_note

    def test_redemption_date_computed(self) -> None:
        bought = date(2026, 5, 1)
        view = self._view(bought, 180)
        assert view.redemption_date() == date(2026, 10, 28)
