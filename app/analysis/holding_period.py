"""从基金名称解析**最短持有期**（场外持有期/定开基金的封闭期）。

为什么需要
----------
场外基金里有很大一类是**持有期基金**，名字里直接写着锁定期：

    华泰保兴尊睿**6个月持有**债券发起A       -> 180 天
    某某**三年持有**期混合A                  -> 1095 天
    某某**一年定开**债券A                    -> 365 天（定开另有开放窗口，此处保守按下限）
    某某**90天滚动持有**中短债A              -> 90 天

不识别会导出**做不到的建议**：程序让用户"减仓"，但这只基金在封闭期内
**根本不能赎回**（用户持仓 018846 就是这类，锁 6 个月）。

设计取舍
--------
* **只认名称里的显式表述，不猜**。名称没有锁定期字样就返回 0
  （普通开放式基金确实随时可赎回）。
* 定开基金（定期开放）的真实可赎回日取决于**开放窗口**，名称判不出来；
  这里按"最短持有下限"保守处理（宁可低估可赎回时间，也不要给出错误的可卖结论）。
* 解析失败不影响主流程——锁定期只是**可执行性提示**，不是估值依据。
"""

from __future__ import annotations

import re

#: 中文数字 -> 阿拉伯数字
_CN_NUM = {"一": 1, "两": 2, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6,
           "七": 7, "八": 8, "九": 9, "十": 10, "十一": 11, "十二": 12,
           "十八": 18, "二十四": 24, "三十六": 36}

#: 触发锁定的关键词（名称里出现即认为是持有期/定开产品）
_LOCK_WORDS = ("持有", "定开", "封闭", "锁定")

#: 一年按 365 天（与赎回费按自然日的口径一致）
_DAYS_PER_YEAR = 365


def has_lock_keyword(name: str | None) -> bool:
    """名称是否含锁定期关键词（持有/定开/封闭/锁定）。

    单独暴露给展示层：名称看起来是持有期产品、但解析不出天数时，
    必须提示"未知"，不能静默当成无锁定（L-13）。
    """
    if not name:
        return False
    text = str(name).replace("（", "(").replace("）", ")")
    return any(word in text for word in _LOCK_WORDS)


def _to_int(token: str) -> int | None:
    token = token.strip()
    if not token:
        return None
    if token.isdigit():
        return int(token)
    return _CN_NUM.get(token)


def parse_holding_period(name: str | None) -> int:
    """从基金名称解析最短持有天数；识别不到返回 0。

    Args:
        name: 基金全称，如「华泰保兴尊睿6个月持有债券发起A」。

    Returns:
        最短持有天数（0 表示无锁定 / 无法识别）。

    Examples:
        >>> parse_holding_period("华泰保兴尊睿6个月持有债券发起A")
        180
        >>> parse_holding_period("某某三年持有期混合A")
        1095
        >>> parse_holding_period("易方达沪深300ETF联接A")
        0
    """
    if not has_lock_keyword(name):
        return 0
    text = str(name).replace("（", "(").replace("）", ")")

    # 1) 年：6个月 / 三年 / 1年
    year = re.search(r"([0-9]+|[一二两三四五六七八九十]+)\s*年", text)
    # 2) 月：6个月 / 六个月 / 18个月
    month = re.search(r"([0-9]+|[一二两三四五六七八九十]+)\s*个?\s*月", text)
    # 3) 天：90天 / 180天滚动持有
    day = re.search(r"([0-9]+)\s*天", text)

    if month:
        value = _to_int(month.group(1))
        if value:
            return min(int(value), 60) * 30  # 上限 5 年，避免把"6个月"以外的怪数字放大
    if year:
        value = _to_int(year.group(1))
        if value:
            return min(int(value), 5) * _DAYS_PER_YEAR
    if day:
        value = _to_int(day.group(1))
        if value:
            return min(int(value), 3650)
    return 0


def lock_days_for(name: str | None, explicit: int | None = None) -> int:
    """优先用显式设置，否则从名称解析。"""
    if explicit:
        return int(explicit)
    return parse_holding_period(name)
