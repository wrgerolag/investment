"""消息面采集时点：一天要采多次，因为错过一次就永久空洞。

背景（2026-11-04 实测）
----------------------
快讯源（财联社 / 东财 / 同花顺 / 新浪 / 富途）只返回"当前最新 N 条"，
**没有按日期回溯的能力**。服务当天没开机 → 那一刻的 cron 没跑 →
这一整天 `news_items` 就是 0 条，而且不报错。

实测近 20 个交易日：4 天完全 0 条（10-21/23/27/30），另有 9 天只剩
「东财财经早餐」1 条（早餐源是每日单篇，与时点无关）。

同花顺 `GET /api/news/flash/list` 是游标式（seq）翻页，同样没有日期参数，
**补不了历史**。所以只能把采集窗口打散 —— 这些测试锁住的就是这件事。
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from app.config import ScheduleSettings

EXAMPLE = Path(__file__).resolve().parent.parent / "config.example.yaml"


def test_main_time_comes_first_then_extras():
    s = ScheduleSettings(news_time="16:05", news_extra_times=["10:05", "12:05"])
    assert s.news_times_all() == [(16, 5), (10, 5), (12, 5)]


def test_duplicate_slots_are_collapsed():
    """把主时点又写进补充时点，不该注册两次。

    重复注册会撞 job id，`replace_existing=True` 会悄悄吞掉一个 ——
    看起来配置生效了，实际少跑一个时点。
    """
    s = ScheduleSettings(news_time="16:05", news_extra_times=["16:05", "10:05", "10:05"])
    assert s.news_times_all() == [(16, 5), (10, 5)]


def test_yaml_sexagesimal_int_is_recovered():
    """YAML 1.1 会把 `10:05` 解析成 605（10*60+5），必须还原成 10:05。

    按 /100、%100 还原会得到 06:05 —— 静默错 4 小时，比报错更糟。
    """
    s = ScheduleSettings(news_extra_times=[605, 965])
    assert (10, 5) in s.news_times_all()
    assert (16, 5) in s.news_times_all()


def test_invalid_time_is_rejected():
    with pytest.raises(ValueError):
        ScheduleSettings(news_extra_times=["25:00"])
    with pytest.raises(ValueError):
        ScheduleSettings(news_extra_times=[9999])


def test_empty_extras_still_yield_main_slot():
    """允许清空补充时点（回到"一天一次"的老行为），不能因此崩掉。"""
    s = ScheduleSettings(news_time="16:05", news_extra_times=[])
    assert s.news_times_all() == [(16, 5)]


def test_single_string_is_accepted():
    s = ScheduleSettings(news_extra_times="11:05")
    assert (11, 5) in s.news_times_all()


def test_example_config_times_are_quoted_strings():
    """模板里所有采集时点必须是字符串。

    `news_extra_times` 是列表，容易写成不带引号的 `10:05`；
    虽然代码能兜住（见上面的六十进制还原），但模板仍应写对 ——
    它是所有人复制配置的起点。
    """
    data = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    slots = data["schedule"]["news_extra_times"]
    assert slots, "模板里应有补充时点"
    for slot in slots:
        assert isinstance(slot, str), f"{slot!r} 被解析成 {type(slot).__name__}，需要加引号"
        assert len(slot) == 5 and slot[2] == ":"
