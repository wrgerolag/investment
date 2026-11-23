"""基金执行闸门的离线测试（不联网、不连库）。

这块的判定直接决定"要不要下单"，所以测试的重点不是"能解析"，
而是**什么情况下必须拦、什么情况下绝对不能拦**：
* 数据源说暂停申购 → 必须 blocked；
* 资料过期/缺失/人工录入 → 只能 warn（宁可少拦，不可误拦）；
* 日限额比计划金额小 → blocked（否则用户按计划下单会被拒）。
"""

from __future__ import annotations

from datetime import date, datetime

import pytest

from app.data import fund_profile as fp

TODAY = date(2026, 10, 20)

PURCHASE = {
    "name": "华泰保兴尊睿6个月持有债券发起A",
    "type": "债券型-普通债券",
    "status": "开放申购",
    "redeem": "开放赎回",
    "min": 10.0,
    "limit": 1.0e11,
    "fee": 0.04,
}

BASIC = {
    "基金名称": "华泰保兴尊睿6个月持有债券发起A",
    "基金全称": "华泰保兴尊睿6个月持有期债券型发起式证券投资基金",
    "基金类型": "债券型-普通债券",
    "基金公司": "华泰保兴基金管理有限公司",
    "基金经理": "黄晓东 张挺",
    "最新规模": "195.55亿",
    "成立时间": "2023-09-07",
}


def _profile(**overrides) -> fp.FundProfile:
    base = {
        "code": "018846",
        "name": "华泰保兴尊睿6个月持有债券发起A",
        "purchase_status": "open",
        "redeem_status": "open",
        "scale_cny": 1.9555e10,
        "inception_date": date(2023, 9, 7),
        "lock_days": 0,
        "source": "akshare",
        "fetched_at": datetime(2026, 10, 20, 9, 0),
    }
    base.update(overrides)
    return fp.FundProfile(**base)


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("195.55亿", 1.9555e10),
        ("5000万", 5.0e7),
        ("1.2万亿", 1.2e12),
        ("1.2e9", 1.2e9),
        ("1,234.5万", 1.2345e7),
        (1234.5, 1234.5),
    ],
)
def test_parse_scale_cny(raw, expected) -> None:
    assert fp.parse_scale_cny(raw) == pytest.approx(expected)


@pytest.mark.parametrize("raw", [None, "", "--", "暂无", "很大", "-5", True])
def test_parse_scale_cny_rejects_garbage(raw) -> None:
    assert fp.parse_scale_cny(raw) is None


def test_parse_daily_limit_treats_sentinel_as_unlimited() -> None:
    assert fp.parse_daily_limit(1.0e11) is None  # akshare 的"无限制"
    assert fp.parse_daily_limit(1.0e9) is None  # 10 亿，对个人账户等价不限
    assert fp.parse_daily_limit(1.0e7) == pytest.approx(1.0e7)
    assert fp.parse_daily_limit(0) is None
    assert fp.parse_daily_limit("1000") == pytest.approx(1000.0)
    assert fp.parse_daily_limit(None) is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("开放申购", "open"),
        ("限大额", "limited"),
        ("暂停申购", "suspended"),
        ("封闭期", "suspended"),
        ("", "unknown"),
        (None, "unknown"),
        ("奇怪的词", "unknown"),
    ],
)
def test_normalize_status(raw, expected) -> None:
    assert fp.normalize_status(raw) == expected


def test_parse_akshare_date() -> None:
    assert fp.parse_akshare_date("2023-09-07") == date(2023, 9, 7)
    assert fp.parse_akshare_date("20230907") == date(2023, 9, 7)
    assert fp.parse_akshare_date("NaT") is None
    assert fp.parse_akshare_date(None) is None


def test_fmt_money() -> None:
    assert fp.fmt_money(1.9555e10) == "195.55 亿"
    assert fp.fmt_money(5.0e7) == "5000.00 万"
    assert fp.fmt_money(1234.0) == "1,234.00 元"
    assert fp.fmt_money(None) == "未知"


# ---------------------------------------------------------------------------
# 组装
# ---------------------------------------------------------------------------


def test_build_profile_from_real_shaped_fixtures() -> None:
    profile = fp.build_profile("018846", PURCHASE, BASIC)

    assert profile.name.startswith("华泰保兴尊睿")
    assert profile.company == "华泰保兴基金管理有限公司"
    assert profile.scale_cny == pytest.approx(1.9555e10)
    assert profile.inception_date == date(2023, 9, 7)
    assert profile.purchase_status == "open"
    assert profile.redeem_status == "open"
    assert profile.daily_limit_cny is None  # 1e11 归一成"不限"
    assert profile.lock_days == 180  # 名称里的"6个月持有"
    assert profile.source == "akshare"


def test_build_profile_without_basic_info_still_works() -> None:
    profile = fp.build_profile("009267", {"name": "广发双债添利债券E", "status": "限大额", "limit": 1e7})

    assert profile.name == "广发双债添利债券E"
    assert profile.purchase_status == "limited"
    assert profile.daily_limit_cny == pytest.approx(1e7)
    assert profile.scale_cny is None
    assert profile.lock_days == 0


def test_to_row_serializes_for_database() -> None:
    row = fp.build_profile("018846", PURCHASE, BASIC).to_row()

    assert row["code"] == "018846"
    assert row["purchase_status"] == "open"
    assert row["lock_days"] == 180
    assert row["raw_json"] and "purchase" in row["raw_json"]


# ---------------------------------------------------------------------------
# 执行风险判定（核心）
# ---------------------------------------------------------------------------


def test_suspended_is_blocked() -> None:
    risks = fp.assess_execution_risk(_profile(purchase_status="suspended"), today=TODAY)

    assert [r.level for r in risks] == [fp.LEVEL_BLOCKED]
    assert "暂停申购" in risks[0].reason


def test_limited_over_daily_cap_is_blocked() -> None:
    profile = _profile(purchase_status="limited", daily_limit_cny=1.0e7)

    risks = fp.assess_execution_risk(profile, planned_amount=2.0e7, today=TODAY)

    assert risks[0].level == fp.LEVEL_BLOCKED
    assert "1000.00 万" in risks[0].reason


def test_limited_within_cap_is_only_a_warning() -> None:
    profile = _profile(purchase_status="limited", daily_limit_cny=1.0e7)

    risks = fp.assess_execution_risk(profile, planned_amount=5000, today=TODAY)

    assert risks[0].level == fp.LEVEL_WARN


def test_unknown_status_is_warning_not_block() -> None:
    risks = fp.assess_execution_risk(_profile(purchase_status="unknown"), today=TODAY)

    assert risks[0].level == fp.LEVEL_WARN
    assert "自行确认" in risks[0].reason


def test_small_scale_and_young_fund_are_warnings() -> None:
    profile = _profile(
        scale_cny=3.0e7,
        inception_date=date(2026, 6, 1),
        name="新基金",
    )

    risks = fp.assess_execution_risk(profile, today=TODAY)

    assert all(r.level == fp.LEVEL_WARN for r in risks)
    joined = " ".join(r.reason for r in risks)
    assert "清盘" in joined
    assert "成立仅" in joined


def test_lock_days_is_warned() -> None:
    risks = fp.assess_execution_risk(_profile(lock_days=180), today=TODAY)

    assert any("180 天" in r.reason and "不能赎回" in r.reason for r in risks)


def test_stale_profile_is_warned() -> None:
    profile = _profile(fetched_at=datetime(2026, 10, 1, 9, 0))

    risks = fp.assess_execution_risk(profile, today=TODAY)

    assert any("过期" in r.reason for r in risks)


def test_manual_source_can_never_block() -> None:
    """人工录入/非数据源的事实：即使写着暂停申购，也只能提醒。"""
    profile = _profile(purchase_status="suspended", source="manual")

    risks = fp.assess_execution_risk(profile, today=TODAY)

    assert risks and all(not r.blocked for r in risks)


def test_healthy_fund_has_no_risks() -> None:
    assert fp.assess_execution_risk(_profile(), today=TODAY) == []


def test_blocked_codes_dedupes() -> None:
    risks = [
        fp.ExecutionRisk("A", fp.LEVEL_BLOCKED, "x"),
        fp.ExecutionRisk("A", fp.LEVEL_BLOCKED, "y"),
        fp.ExecutionRisk("B", fp.LEVEL_WARN, "z"),
        fp.ExecutionRisk("C", fp.LEVEL_BLOCKED, "w"),
    ]

    assert fp.blocked_codes(risks) == ["A", "C"]
