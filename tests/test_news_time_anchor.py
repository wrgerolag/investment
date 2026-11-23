"""新闻发布时间「未来时间」缺陷的回归测试。

真实现象（2026-11-17 00:02）
---------------------------
消息面页显示「最新一条 2026/11/17 23:11」，而当时才刚过午夜——**未来 23 小时**。

根因：部分快讯源的发布时间列只有 `23:11:16`（无日期）。`pd.to_datetime`
会补成"今天"，于是凌晨抓到的昨晚新闻变成"今天 23:11"。
`max(published_at)` 被这条未来时间拉高，页面的"最新一条"永远错。

修复：纯时间串锚定到目标新闻日；若仍晚于当前时间，退一天。
"""

from __future__ import annotations

from datetime import date, datetime

from app.data.news import _anchor_time_only

TARGET = date(2026, 11, 17)
NOW = datetime(2026, 11, 17, 0, 5)


def test_late_night_time_moves_to_previous_day() -> None:
    # pandas 会把 "23:11:16" 补成 11-17 23:11，比当前时间晚 23 小时
    published = datetime(2026, 11, 17, 23, 11, 16)

    anchored = _anchor_time_only(published, "23:11:16", TARGET, now=NOW)

    assert anchored == datetime(2026, 11, 16, 23, 11, 16)


def test_early_time_stays_on_target_day() -> None:
    published = datetime(2026, 11, 17, 0, 1)

    anchored = _anchor_time_only(published, "00:01", TARGET, now=NOW)

    assert anchored == datetime(2026, 11, 17, 0, 1)


def test_full_datetime_is_not_guessed() -> None:
    published = datetime(2026, 11, 17, 10, 30)

    anchored = _anchor_time_only(published, "2026-11-17 10:30:00", TARGET, now=NOW)

    assert anchored == published


def test_none_stays_none() -> None:
    assert _anchor_time_only(None, "23:11:16", TARGET, now=NOW) is None
