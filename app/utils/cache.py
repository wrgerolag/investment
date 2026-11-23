"""进程内小缓存：避免同一份数据在一次请求里被反复计算。

为什么需要
----------
实测 `/pick` 一次请求里市场温度被算了 **3 次**、筛选器跑了 **2 次**
（日志里能看到连续三条"计算市场温度：2026-10-15"）。原因是：

    /pick -> screen_report            (内部算一次市场温度)
          -> ActionPlanBuilder.run(market=None)  (又算一次)
          -> 模板渲染时 stats / coverage 各查一次库

单次只慢几百毫秒，但这类"同一份数据算多遍"会随页面变复杂而放大。

设计取舍
--------
* **只做进程内缓存，不引第三方**（不为了缓存加一个 redis 依赖）。
* **按「交易日」失效，不按秒**：市场温度、筛选结果这类数据一天只变一次
  （收盘后 15:30/16:00 才更新）。按秒缓存会让用户刷不到最新数据，
  按天缓存才是对的粒度。
* **提供 `clear()`**：同步/评分任务跑完后应主动清一次，
  这样"刚更新完数据就刷页面"能立刻看到新结果。
* **线程安全**：Web 是异步的，但 `run_in_threadpool` 会并发；
  用一把锁保护字典，避免并发写坏。
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import date
from typing import Any, TypeVar

from loguru import logger

T = TypeVar("T")

#: 缓存键 -> (所属交易日, 值)
_CACHE: dict[str, tuple[date, Any]] = {}
_LOCK = threading.Lock()

#: 命中/未命中统计（便于确认缓存真的生效，而不是自我安慰）
STATS = {"hit": 0, "miss": 0, "put": 0}


def today() -> date:
    """当前日期。抽成函数是为了测试能打桩（与项目其它模块一致）。"""
    return date.today()


def memo(key: str, factory: Callable[[], T], *, day: date | None = None) -> T:
    """取缓存；没有就调 `factory` 算一次并存入。

    Args:
        key: 缓存键。**必须能区分不同的入参**（如把组合规模拼进去），
             否则不同参数会拿到同一个结果。
        factory: 真正的计算函数，只在未命中时调用。
        day: 缓存所属交易日；默认今天。跨日自动失效。

    Returns:
        `factory()` 的结果（可能来自缓存）。
    """
    stamp = day or today()
    with _LOCK:
        cached = _CACHE.get(key)
        if cached is not None and cached[0] == stamp:
            STATS["hit"] += 1
            return cached[1]  # type: ignore[no-any-return]
        STATS["miss"] += 1

    # 计算放在锁外：算得慢也不该阻塞其它请求
    value = factory()
    with _LOCK:
        _CACHE[key] = (stamp, value)
        STATS["put"] += 1
    return value


def clear(reason: str = "") -> int:
    """清空缓存。返回清掉的条目数。

    数据更新（同步行情、重算评分）后应调用一次，
    否则用户会看到"刚更新完但页面还是旧的"。
    """
    with _LOCK:
        count = len(_CACHE)
        _CACHE.clear()
    if count and reason:
        logger.debug(f"[缓存] 已清空 {count} 条（{reason}）")
    return count


def stats() -> dict[str, Any]:
    """缓存统计（命中率）。用于确认优化真的有效。"""
    total = STATS["hit"] + STATS["miss"]
    return {
        **STATS,
        "条目数": len(_CACHE),
        "命中率": (STATS["hit"] / total) if total else 0.0,
    }


def reset_stats() -> None:
    """只重置计数，不动缓存内容（测试用）。"""
    STATS.update({"hit": 0, "miss": 0, "put": 0})


__all__ = ["memo", "clear", "stats", "reset_stats", "today"]
