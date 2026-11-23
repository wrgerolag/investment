"""服务端事件流（SSE）`GET /api/events` —— **本文件即权威契约**。

为什么是后端定契约
==================
设计规范里这个端点的约定是"以后端实现为准，前端按契约驱动适配"。
原因很实际：事件类型、心跳节奏、断线重连策略一旦由前端臆测，
就会出现"进度条永远停在 0%"这种不报错、但让人失去信任的问题。
所以这里把线上真实会发出的每一种帧都写死并在此文档化。

传输格式
--------
标准 `text/event-stream`，每帧::

    id: 12
    event: task
    data: {"running": true, ...}
    <空行>

连接建立时**先发 `retry: 3000`**，然后立刻发 `hello`
（前端不必等第一个心跳就能拿到初始状态）。

事件清单
--------
`hello`        连接建立时的全量快照
               `{server_time, version, freshness, task}`
`task`         补深（长任务）状态**变化时**推送，没有变化不推
               `{running, message, percent, pending, stocks_total,
                 stalled, started_at, finished_at, error}`
`data_updated` 本地行情水位发生变化时推送（同步/补深跑完之后自然触发）
               `{latest_trade_date, expected_trade_date, lag_trading_days, level}`
`tracking_updated` 持仓跟踪的「紧急项」集合发生变化时推送（标记已执行的条件单 /
               实际持仓触发止损卖出或止盈减仓）。只推卖出 / 减仓这类真正需要
               动作的标的，持有类不推——否则价格小幅波动会刷屏。前端据此弹
               提醒并刷新角标。**只在 (code, action) 紧急集合变化时推**，稳定。
`news_updated` 消息面水位发生变化时推送（抓新闻 / 抽事件 / 物化因子之后自然触发）
               `{latest_news_date, items, events, factor_at}`
               —— 行情水位**不会**因为抓了新闻而变化，所以消息面必须单独看，
               否则"跑完 afc news fetch，页面毫无反应"这种不报错的问题会长期存在。
`ping`         心跳，每 15s 一帧，用来证明链路还活着
               `{server_time, lag_trading_days, level}`
`close`        服务端主动结束本次流（到达单连接时长上限）
               `{reason}` —— 标准 `EventSource` 会自动重连，无需前端处理

重连与生命周期
--------------
* 浏览器 `EventSource` 自带重连，`retry: 3000` 指定 3 秒；
* 单个连接最长 `MAX_STREAM_SECONDS`（10 分钟）后发 `close` 并结束，
  这是为了**不让客户端消失后留下一个永远空转的事件流**——
  Windows 上关闭标签页不一定会触发及时的断开检测；
* 事件流是**异步生成器**：等待走 `anyio.sleep`（零线程），只有阻塞的快照查询
  经 `anyio.to_thread.run_sync` 短暂借用线程池 worker。同步生成器会让每条连接
  几乎全程占住一个 worker（anyio 默认池上限 40），把 REST 一起拖死，见 #22；
* 快照读还要**跨连接共享**（`_shared_snapshot`）：同一种快照在 TTL 内只算一次，
  N 条连接共用结果。只改异步不够——`task_snapshot` 单次要跑约 2 秒的库内聚合，
  20 条连接各算一遍就把服务端共享资源占满，实测 REST P95 从 190ms 涨到 6457ms；
* 服务端**不做消息补发**：所有状态都能通过 REST 重新拉到，
  SSE 只是加速通道。因此前端丢了事件不会丢数据。

快照共享的 TTL（`_SNAPSHOT_TTL`）
--------------------------------
每种快照的缓存时长都**小于它自己的轮询间隔**，所以推送节奏不变、
只是不再重复计算：行情 5s（轮询 15s）、消息面 5s（轮询 10s）、
持仓跟踪 15s（轮询 60s）、补深状态与状态文件指纹各 1s（检查 2s）。
代价是 hello 里的快照最多旧 TTL 秒；前端本来就会用 REST 拉全量，
SSE 只是加速通道，因此这个时滞不影响正确性。

为什么不轮询 deepen 状态每秒一次
--------------------------------
`deepen_jobs.status()` 要跑几个库内聚合（几百万行）。如果每个打开的页面
每秒都问一次，本地库会被长期空转的查询拖慢。
这里改为"**状态文件 mtime 变了才重算**"，没变化时只读一个小 JSON 文件的 `stat()`，
代价几乎为零。
"""

from __future__ import annotations

import asyncio
import json
import time
import weakref
from asyncio import CancelledError
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import date, datetime
from typing import Any

import anyio
import anyio.to_thread
from loguru import logger

from app import __version__
from app.config import AppSettings

#: 浏览器重连间隔（毫秒）
RETRY_MS = 3000
#: 心跳间隔（秒）
HEARTBEAT_SECONDS = 15
#: 任务状态文件检查间隔（秒）——只是 `stat()`，很便宜
TASK_WATCH_SECONDS = 2
#: 行情水位检查间隔（秒）——一次 max(trade_date) 查询
DATA_POLL_SECONDS = 15
#: 消息面水位检查间隔（秒）——三张小表上的聚合，比行情还便宜
NEWS_POLL_SECONDS = 10
#: 持仓跟踪检查间隔（秒）——只在「紧急项集合」变化时推 tracking_updated
TRACKING_POLL_SECONDS = 60
#: 单个连接最长存活（秒）
MAX_STREAM_SECONDS = 600

#: 跨连接共享快照的缓存时长（秒）。每一项都**小于对应的轮询间隔**，
#: 因此推送节奏与线上契约不变，只是不再让 N 条连接各算一遍同样的聚合。
_SNAPSHOT_TTL: dict[str, float] = {
    "data": 5.0,
    "task": 1.0,
    "news": 5.0,
    "tracking": 15.0,
    "signature": 1.0,
}


class _SnapshotEntry:
    """一种快照的共享槽位：单飞锁 + 上次结果 + 上次计算时刻。"""

    __slots__ = ("at", "lock", "value")

    def __init__(self) -> None:
        self.lock = anyio.Lock()
        self.value: Any = None
        self.at = float("-inf")


#: 按事件循环分桶（anyio 的锁与线程池都绑定循环；测试里每个用例一个新循环）。
#: 用弱键，循环被回收后槽位自动消失，不会攒下无主缓存。
_SNAPSHOT_HUB: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def _hub_entries() -> dict[str, _SnapshotEntry]:
    loop = asyncio.get_running_loop()
    entries = _SNAPSHOT_HUB.get(loop)
    if entries is None:
        entries = {}
        _SNAPSHOT_HUB[loop] = entries
    return entries


async def _shared_snapshot(
    name: str,
    reader: Callable[[], Any],
    default: Any,
    *,
    clock: Callable[[], float] = time.monotonic,
) -> Any:
    """同一种快照在 TTL 内只算一次，其余连接直接复用（单飞，不排队重算）。

    为什么必须有这一层（#22 实测）
    ------------------------------
    `task_snapshot` 单次约 2 秒：`daily_bars` 1700 万行上的 `GROUP BY code` 聚合。
    20 条 SSE 建连时各算一遍 = 20 个并发重聚合，把服务端共享资源占满，
    `/api/freshness` 的 P95 从 190ms 涨到 6457ms（34 倍）。把同样 20 个聚合放到
    **独立进程**里跑，服务端 REST 只涨到 345ms（1.6 倍）——可见瓶颈是
    「服务进程内被 N 倍重复计算占满」，不是 PostgreSQL 本身算不动。
    共享后 N 条连接最多触发 1 次计算，线程占用与库内负载都与连接数解耦。

    失败不写缓存：否则一次查询异常会把默认值钉住整个 TTL。
    """
    entries = _hub_entries()
    entry = entries.get(name)
    if entry is None:
        entry = entries[name] = _SnapshotEntry()
    ttl = _SNAPSHOT_TTL[name]

    if entry.value is not None and clock() - entry.at < ttl:
        return entry.value

    async with entry.lock:
        # 双检：等锁期间可能已有别的连接算好了，直接用它的结果
        if entry.value is not None and clock() - entry.at < ttl:
            return entry.value
        try:
            value = await anyio.to_thread.run_sync(reader)
        except Exception as exc:  # noqa: BLE001 - SSE 不能因一次查询失败就断流
            logger.debug(f"[SSE] 读取快照失败（用默认值继续）：{exc}")
            return default
        entry.value = value
        entry.at = clock()
        return value


def sse_frame(event: str, payload: dict[str, Any], *, event_id: int | None = None) -> str:
    """把一条事件编码成 SSE 帧（含结尾空行）。

    `json.dumps` 默认不产生换行，所以 `data:` 永远是单行——
    多行 data 需要每行都带 `data:` 前缀，是常见的手写 bug，这里从根上避开。
    """
    lines: list[str] = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event}")
    lines.append("data: " + json.dumps(payload, ensure_ascii=False, default=str))
    return "\n".join(lines) + "\n\n"


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def freshness_snapshot(settings: AppSettings) -> dict[str, Any]:
    """当前行情水位（查不出来就返回 unknown，绝不让流断掉）。

    必须与 REST `/api/freshness` 同形状（含 `execution`）：前端 hello 事件会
    整体覆盖 `["freshness"]` 缓存，缺键会让「生成计划」按钮重连后突然变灰。
    """
    from app.data.freshness import check_freshness, execution_payload

    try:
        snap = check_freshness(settings).to_dict()
    except Exception as exc:  # noqa: BLE001 - SSE 不能因为一次查询失败就断流
        logger.warning(f"[SSE] 读取数据新鲜度失败：{exc}")
        return {"level": "unknown", "lag_trading_days": 0, "as_of": str(date.today())}
    snap["execution"] = execution_payload(settings)
    snap["as_of"] = str(date.today())
    return snap


def task_snapshot(settings: AppSettings) -> dict[str, Any]:
    """补深任务状态（完整版，含按库重算的百分比）。"""
    from app.web.jobs import deepen_jobs

    try:
        return deepen_jobs.status(settings).to_dict()
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[SSE] 读取补深状态失败：{exc}")
        return {"running": False, "message": "补深状态不可用", "percent": 0.0}


def tracking_snapshot(settings: AppSettings) -> dict[str, Any]:
    """持仓持续跟踪快照：标记已执行的条件单 + 实际持仓的卖出 / 加仓 / 减仓建议。

    只挑「紧急项」（止损卖出 / 止盈减仓）用于主动推送，避免把持有类噪声推到前端。
    SSE 不能因一次查询失败就断流，所以失败也返回空结构。
    """
    try:
        from app.analysis.holding_advisor import list_tracking_advice

        advice = list_tracking_advice(settings)
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"[SSE] 持仓跟踪快照失败（忽略）：{exc}")
        return {"items": [], "counts": {}, "market_score": None, "generated_at": None}
    urgent = [it for it in advice.get("items", []) if it.get("action") in ("sell", "reduce")]
    return {
        "items": urgent,
        "counts": advice.get("counts", {}),
        "market_score": advice.get("market_score"),
        "generated_at": advice.get("generated_at"),
    }


def _not_null(value: Any) -> Any:
    """pandas 把 SQL NULL 变成 NaN，而 `nan is not None`——显式过滤掉。

    （这个坑在本项目里踩过多次，见 `plan_tracking._num` 的注释。）
    """
    if value is None or value != value:
        return None
    return value


def news_snapshot(settings: AppSettings) -> dict[str, Any]:
    """消息面水位：新闻/事件/因子的"最近动静"。

    抓新闻写 `news_items`、抽事件写 `news_event`、物化因子写 `news_factor`，
    任何一步做完这里都会变，前端据此刷消息面。

    **三张表各查一次、各自兜底**。不要试图用一条 SQL 包三张表：
    缺任何一张表整条查询都会炸，而"消息面不自动更新"正是一种不报错、
    只是安静失效的问题，不能再叠一个同类问题上去。也**不要**指望
    `CASE WHEN to_regclass('news_event') IS NOT NULL THEN (SELECT ...)` 能救场——
    PostgreSQL 在规划期就会解析子查询里的表名，缺表照样报错（实测过）。
    """
    from sqlalchemy import text

    from app.db import get_engine, read_df

    engine: Any = None

    def row(sql: str) -> dict[str, Any]:
        """跑一条聚合；失败（含建连失败）只让这一路归零，不拖垮其他两路。"""
        nonlocal engine
        try:
            if engine is None:
                engine = get_engine(settings)
            frame = read_df(text(sql), engine=engine)
            return frame.iloc[0].to_dict() if not frame.empty else {}
        except Exception as exc:  # noqa: BLE001 - 逐表兜底，见函数文档
            logger.debug(f"[SSE] 消息面水位查询失败（忽略）：{exc}")
            return {}

    items = row("SELECT max(news_date) AS latest, count(*) AS total FROM news_items")
    events = row("SELECT count(*) AS total FROM news_event")
    factor = row("SELECT max(computed_at) AS latest FROM news_factor")

    latest = _not_null(items.get("latest"))
    factor_at = _not_null(factor.get("latest"))
    return {
        "latest_news_date": str(latest) if latest is not None else None,
        "items": int(_not_null(items.get("total")) or 0),
        "events": int(_not_null(events.get("total")) or 0),
        "factor_at": str(factor_at) if factor_at is not None else None,
    }


def _state_signature() -> str:
    """任务状态文件的"指纹"：mtime + size。没变化就不必重算。"""
    from app.web.jobs import _state_path  # noqa: PLC0415 - 避免与 jobs 循环导入

    try:
        stat = _state_path().stat()
    except OSError:
        return "absent"
    return f"{stat.st_mtime_ns}:{stat.st_size}"


async def event_stream(
    settings: AppSettings,
    *,
    max_seconds: int = MAX_STREAM_SECONDS,
    task_reader: Callable[[], dict[str, Any]] | None = None,
    data_reader: Callable[[], dict[str, Any]] | None = None,
    news_reader: Callable[[], dict[str, Any]] | None = None,
    tracking_reader: Callable[[], dict[str, Any]] | None = None,
    signature_reader: Callable[[], str] | None = None,
    sleep: Callable[[float], Awaitable[None]] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> AsyncIterator[str]:
    """生成 SSE 帧序列（**异步**生成器，等待期间不占任何线程）。

    为什么必须异步（#22，实测过的容量缺陷）
    --------------------------------------
    Starlette 拿到同步生成器时走 `iterate_in_threadpool`：每次 `next()` 都借一个
    anyio 默认线程池 worker（上限 **40**），而本函数在生成器内部睡 1 秒，
    等于每条连接**每秒占住一个 worker 约 1 秒**、最长 600 秒。FastAPI 的 `def`
    端点（本项目 REST 全部是）共用同一个池，于是并发 SSE 逼近 40 时整站 REST 排队。
    改异步后：等待走 `anyio.sleep`（零线程），只有**阻塞的快照查询**经
    `anyio.to_thread.run_sync` 短暂借用 worker（毫秒级），长连接不再占满池。

    但只改异步**实测不够**：20 条连接各跑一遍 `task_snapshot`（单次约 2 秒的
    千万行聚合）仍把 REST 的 P95 从 190ms 抬到 6457ms。所以生产路径再经
    `_shared_snapshot` 共享——同一种快照 TTL 内只算一次，负载与连接数解耦。
    注入读取器时绕过共享层，测试仍能逐次控制返回值。

    所有 I/O 入口都可注入，测试里可以直接把时钟和读取器换掉，
    不需要真跑十分钟。
    """
    read_task = task_reader or (lambda: task_snapshot(settings))
    read_data = data_reader or (lambda: freshness_snapshot(settings))
    read_news = news_reader or (lambda: news_snapshot(settings))
    read_tracking = tracking_reader or (lambda: tracking_snapshot(settings))
    read_signature = signature_reader or _state_signature
    wait = sleep or anyio.sleep

    # 注入读取器时**绕过共享层**：测试要逐次控制返回值，缓存会让第二次拿到旧值。
    # 生产路径（未注入）才共享，键是快照名而不是 lambda 对象——每条连接的
    # lambda 都是新建的，按对象做键等于没共享。
    injected = {
        "data": data_reader is not None,
        "task": task_reader is not None,
        "news": news_reader is not None,
        "tracking": tracking_reader is not None,
        "signature": signature_reader is not None,
    }
    readers: dict[str, Callable[[], Any]] = {
        "data": read_data,
        "task": read_task,
        "news": read_news,
        "tracking": read_tracking,
        "signature": read_signature,
    }

    async def snap(name: str, default: Any) -> Any:
        reader = readers[name]
        if injected[name]:
            return await _safe_async(reader, default)
        return await _shared_snapshot(name, reader, default, clock=clock)

    yield f"retry: {RETRY_MS}\n\n"

    seq = 0
    started = clock()

    def emit(event: str, payload: dict[str, Any]) -> str:
        nonlocal seq
        seq += 1
        return sse_frame(event, payload, event_id=seq)

    data = await snap("data", {"level": "unknown"})
    task = await snap("task", {"running": False})
    yield emit(
        "hello",
        {
            "server_time": _now_iso(),
            "version": __version__,
            "freshness": data,
            "task": task,
        },
    )

    last_signature = await snap("signature", "absent")
    last_task_key = _task_key(task)
    last_data_date = data.get("latest_trade_date")
    news = await snap("news", {"latest_news_date": None})
    last_news_key = _news_key(news)
    last_task_at = clock()
    last_data_at = last_task_at
    last_news_at = last_task_at
    last_ping_at = last_task_at
    tracking = await snap("tracking", {"items": [], "counts": {}})
    last_tracking_key = _tracking_key(tracking)
    last_tracking_at = last_task_at

    try:
        while clock() - started < max_seconds:
            now = clock()

            # ---- 长任务：只有状态文件变了才重算（避免持续跑库内聚合）----
            signature = await snap("signature", last_signature)
            if signature != last_signature:
                last_signature = signature
                task = await snap("task", task)
                key = _task_key(task)
                if key != last_task_key:
                    last_task_key = key
                    yield emit("task", task)
                last_task_at = now
            elif now - last_task_at >= 20 and task.get("running"):
                # 任务在跑但状态文件没动（可能卡在大批处理里），每 20s 重算一次，
                # 让前端的"停滞告警"能凭真实数据判断，而不是靠猜。
                task = await snap("task", task)
                key = _task_key(task)
                if key != last_task_key:
                    last_task_key = key
                    yield emit("task", task)
                last_task_at = now

            # ---- 行情水位：变了才推 data_updated ----
            if now - last_data_at >= DATA_POLL_SECONDS:
                last_data_at = now
                fresh = await snap("data", data)
                data = fresh
                if fresh.get("latest_trade_date") != last_data_date:
                    last_data_date = fresh.get("latest_trade_date")
                    yield emit(
                        "data_updated",
                        {
                            "latest_trade_date": fresh.get("latest_trade_date"),
                            "expected_trade_date": fresh.get("expected_trade_date"),
                            "lag_trading_days": fresh.get("lag_trading_days"),
                            "level": fresh.get("level"),
                        },
                    )
                    # 行情变了，立刻重算持仓跟踪（不等下一个 60s 轮询）
                    last_tracking_at = now - TRACKING_POLL_SECONDS

            # ---- 持仓跟踪：紧急项集合变了才推 tracking_updated ----
            if now - last_tracking_at >= TRACKING_POLL_SECONDS:
                last_tracking_at = now
                tracking = await snap("tracking", tracking)
                key = _tracking_key(tracking)
                if key != last_tracking_key:
                    last_tracking_key = key
                    yield emit("tracking_updated", tracking)

            # ---- 消息面水位：抓取/抽取/物化后推 news_updated ----
            if now - last_news_at >= NEWS_POLL_SECONDS:
                last_news_at = now
                news = await snap("news", news)
                key = _news_key(news)
                if key != last_news_key:
                    last_news_key = key
                    yield emit("news_updated", news)

            # ---- 心跳 ----
            if now - last_ping_at >= HEARTBEAT_SECONDS:
                last_ping_at = now
                yield emit(
                    "ping",
                    {
                        "server_time": _now_iso(),
                        "lag_trading_days": data.get("lag_trading_days", 0),
                        "level": data.get("level", "unknown"),
                    },
                )

            await wait(1)
    except (GeneratorExit, CancelledError):
        # 客户端断开：**不要吞掉**，让生成器正常收尾（Starlette 依赖它回收资源）
        logger.debug("[SSE] 客户端断开，结束事件流")
        raise
    finally:
        logger.debug(f"[SSE] 事件流结束，共发送 {seq} 帧")

    yield emit("close", {"reason": "max_duration", "seconds": max_seconds})


def _tracking_key(tracking: dict[str, Any]) -> tuple[Any, ...]:
    """「紧急项是否变化」的比较键：只看卖出 / 减仓的 (code, action) 集合。

    用集合而不是计数，避免同一标的反复进出紧急态时刷屏；
    也不含 market_score，否则每次同步都推一次。
    """
    urgent = tracking.get("items", []) or []
    return tuple(sorted((it.get("code"), it.get("action")) for it in urgent))


def _news_key(news: dict[str, Any]) -> tuple[Any, ...]:
    """消息面"是否变化"的比较键：日期 + 两个计数 + 因子物化时间。"""
    return (
        news.get("latest_news_date"),
        news.get("items"),
        news.get("events"),
        news.get("factor_at"),
    )


def _task_key(task: dict[str, Any]) -> tuple[Any, ...]:
    """用于"是否变化"的比较键：只挑真正会变的字段，避免浮点抖动造成刷屏。"""
    return (
        task.get("running"),
        task.get("last_progress_at"),
        task.get("finished_at"),
        task.get("message"),
        task.get("percent"),
        task.get("error"),
        task.get("stalled"),
    )


async def _safe_async(fn: Callable[[], Any], default: Any) -> Any:
    """阻塞读取放进线程池跑（毫秒级借用，不长期占用）；失败用默认值继续。"""
    try:
        return await anyio.to_thread.run_sync(fn)
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"[SSE] 读取快照失败（用默认值继续）：{exc}")
        return default


__all__ = [
    "DATA_POLL_SECONDS",
    "HEARTBEAT_SECONDS",
    "MAX_STREAM_SECONDS",
    "NEWS_POLL_SECONDS",
    "RETRY_MS",
    "TASK_WATCH_SECONDS",
    "TRACKING_POLL_SECONDS",
    "event_stream",
    "freshness_snapshot",
    "news_snapshot",
    "sse_frame",
    "task_snapshot",
    "tracking_snapshot",
]
