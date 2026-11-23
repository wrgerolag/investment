"""谷时（空闲时段）判断：只在便宜的时候调用大模型。

价格差多少
----------
按 DeepSeek 官方定价（2026-10），**空闲时段是高峰时段的一半**：
输入 2 元 → 1 元 / 百万 token，输出 8 元 → 4 元 / 百万 token。
一天抽 60 条新闻，谷时跑能省下一半钱——这是**不需要承担任何风险**的优化。

怎么判断
--------
* 北京时间（本机时区，与项目其它时间语义一致）**周一至周五 09:00–12:00、14:00–18:00** 为高峰；
* **周末与法定节假日全天按空闲**计——这一点用项目自己的交易日历判断，
  而不是简单地看星期几（否则春节那几天会被当成高峰，白等）。
* 读不到交易日历时**按交易日处理**（保守：宁可多等一会儿，也不多花钱）。

为什么放在网关而不是界面
------------------------
界面只能拦住"人手动跑"；定时任务、脚本、将来的新命令都绕不过网关。
真正的成本闸门必须装在唯一的调用入口上。
"""

from __future__ import annotations

from datetime import datetime
from datetime import time as dt_time
from functools import lru_cache
from typing import Any

#: 官方高峰时段（本地时区）
DEFAULT_PEAK_WINDOWS: tuple[str, ...] = ("09:00-12:00", "14:00-18:00")


def _parse_hhmm(text: str) -> dt_time:
    raw = str(text).strip()
    if ":" not in raw:  # 与 config 里的校验保持一致：必须是 HH:MM
        raise ValueError(f"时间格式应为 HH:MM，收到 {text!r}")
    hour_text, _, minute_text = raw.partition(":")
    hour, minute = int(hour_text), int(minute_text or 0)
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"时间超出范围：{text!r}")
    return dt_time(hour, minute)


def parse_windows(raw: Any) -> list[tuple[dt_time, dt_time]]:
    """把 `["09:00-12:00", ...]` 解析成时间区间（左闭右开）。

    Raises:
        ValueError: 格式不对，或结束时间不晚于开始时间。
    """
    windows: list[tuple[dt_time, dt_time]] = []
    for item in raw or ():
        text = str(item).strip()
        if not text:
            continue
        start_text, sep, end_text = text.partition("-")
        if not sep:
            raise ValueError(f"peak_windows 的格式应为 HH:MM-HH:MM，收到 {text!r}")
        start, end = _parse_hhmm(start_text), _parse_hhmm(end_text)
        if end <= start:
            raise ValueError(f"peak_windows 的结束时间必须晚于开始时间：{text!r}")
        windows.append((start, end))
    return windows


@lru_cache(maxsize=1)
def _calendar():
    """本地交易日历（读离线缓存文件，不联网）。读不到就返回 None。"""
    try:
        from app.data.calendar import TradingCalendar

        return TradingCalendar.from_first_available()
    except Exception:  # noqa: BLE001 - 日历不可用不该影响"要不要调用模型"的判断
        return None


def is_trading_day(day) -> bool | None:
    """是否为交易日；`None` 表示日历不可用（无法判断）。"""
    calendar = _calendar()
    if calendar is None:
        return None
    try:
        return bool(calendar.is_trading_day(day))
    except Exception:  # noqa: BLE001
        return None


def is_peak(settings: Any, now: datetime | None = None) -> bool:
    """当前是否处于**高峰时段**（价格贵一倍）。"""
    cfg = getattr(settings, "llm", None)
    if cfg is None:
        return False
    windows = parse_windows(getattr(cfg, "peak_windows", DEFAULT_PEAK_WINDOWS))
    if not windows:
        return False

    moment = now or datetime.now()
    trading = is_trading_day(moment.date())
    if trading is False:  # 周末/法定节假日：全天谷时
        return False

    current = moment.time()
    return any(start <= current < end for start, end in windows)


def current_window_end(settings: Any, now: datetime | None = None) -> datetime | None:
    """如果现在在高峰里，返回这一段的结束时刻（用于提示"等到几点再跑"）。"""
    cfg = getattr(settings, "llm", None)
    windows = parse_windows(getattr(cfg, "peak_windows", DEFAULT_PEAK_WINDOWS) if cfg else ())
    moment = now or datetime.now()
    for start, end in windows:
        if start <= moment.time() < end:
            return moment.replace(hour=end.hour, minute=end.minute, second=0, microsecond=0)
    return None


def describe(settings: Any, now: datetime | None = None) -> str:
    """一句话描述当前时段（`afc llm doctor` 展示用）。"""
    moment = now or datetime.now()
    cfg = getattr(settings, "llm", None)
    windows = parse_windows(getattr(cfg, "peak_windows", DEFAULT_PEAK_WINDOWS) if cfg else ())
    label = "、".join(f"{start.strftime('%H:%M')}-{end.strftime('%H:%M')}" for start, end in windows)
    if is_peak(settings, moment):
        end = current_window_end(settings, moment)
        suffix = f"，{end.strftime('%H:%M')} 之后恢复谷时" if end else ""
        return f"高峰（{label}）{suffix}"
    return f"谷时（高峰时段 {label}，周末/节假日全天谷时）"


__all__ = [
    "DEFAULT_PEAK_WINDOWS",
    "parse_windows",
    "is_trading_day",
    "is_peak",
    "current_window_end",
    "describe",
]
