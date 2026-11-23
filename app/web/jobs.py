"""Web 界面里可启动的**长任务**（补全历史扩池）。

为什么需要这个模块
==================
补全全 A 股历史要十几个小时。用户不想为此开着终端，也不能要求电脑一直不关机。
所以：

    双击桌面快捷方式 -> 打开仪表盘 -> 设置页点「继续补全扩池」-> 后台跑

但这个需求有几个**必须解决的坑**，否则做出来比不做更糟：

1. **两个任务同时跑会互相踩**
   Web 按钮点两次、或 Web 按钮 + 命令行同时跑，会重复抓取、互相拖慢，
   还可能把同一只股票写两遍。
   → 用 **PostgreSQL 咨询锁（advisory lock）**。它跨进程生效，
     所以 Web 和 CLI 也会互斥。锁随连接断开自动释放，
     不会出现"上次崩溃留下死锁、以后永远跑不了"。

2. **进度不能只存在内存里**
   Web 进程重启（或电脑重启）后内存状态就没了。
   → 进度**从数据库推导**（已补深多少只、最早日期分布），
     所以重启后打开设置页，看到的是真实进度，不是"未开始"。

3. **中断必须安全**
   补深是幂等的（同一只股票重复写不会错），所以随时可以停。
   但「已尝试补深」标记必须**边跑边写**，不能等全部跑完才写——
   否则中断后标记全丢，下次又从零开始翻一遍。
   → 分批回填，每批结束就写标记。

4. **卡住要能看出来**
   长任务最怕"看着在跑、其实早挂了"。
   → 记录 `last_progress_at`，前端根据它判断是否长时间无进展。
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from loguru import logger
from sqlalchemy import text

from app.config import AppSettings
from app.data.sync import (
    DEEPEN_BATCH,
    DEEPEN_MARKER_TYPE,
    FULL_HISTORY_PROOF_START,
    FULL_HISTORY_START,
    DeepenLock,
)

#: 「短窗口」的起点：全 A 股第一遍铺底时用的是 `--since 2024-10-01`。
SHORT_WINDOW_START = datetime(2024, 10, 1).date()

# `FULL_HISTORY_PROOF_START` 从 `app.data.sync` 导入，**不在这里重复定义**：
# 它是"这只股票是否已经补深到位"的判据，深度选择与进度统计必须用同一个值，
# 否则会出现"选择器认为没补、统计认为补了"这种自相矛盾的状态。

#: 连续多久没有进展就认为"可能卡住"（秒）。
#:
#: 因为心跳是**逐只**更新的（正常每只 10-30 秒），5 分钟没有心跳
#: 就是真的异常了——不是"跑得慢"。
#:
#: 早先取 20 分钟是错的：那时心跳按 210 只一批更新，
#: 一批要 50 分钟，**任何时刻看起来都像卡住**。
STALL_THRESHOLD_SECONDS = 5 * 60

#: 卡死多久后**由看门狗强制收尾并自动重启**（秒）。
#:
#: 为什么能真收尾：`app.utils.netguard` 已把所有网络调用压到 ~22 秒超时，
#: 所以阻塞最迟几十秒就会抛异常返回，回来就能看到停止标志。
#: 没有超时保护的话这招无效（那时线程永远出不来），
#: 所以这个功能是**建立在 netguard 之上的**。
HANG_RESTART_SECONDS = 15 * 60

#: 一轮补深整批抛异常时，最多自动重试几次。
#:
#: 断网、DNS 抖动、数据源临时挂掉都属于"整批异常"。
#: 不自动重试的话，用户第二天回来发现任务早就死了，白等一晚。
MAX_AUTO_RETRIES = 5

#: 自动重试的退避起点（秒），每次翻倍，给数据源恢复留时间。
RETRY_BACKOFF_SECONDS = 30

#: 看门狗判定卡死后，最多**自动重来几轮**。
#:
#: 与 `MAX_AUTO_RETRIES` 分开计数：那个数的是"整批抛异常"，这个数的是
#: "心跳停了"。共用一个计数会让两种失败互相刷新，变成无限循环。
#: 本计数在**一次任务内只增不减**（有进展也不清零）：否则"跑一段→卡死"
#: 交替出现时永远到不了上限。下次点「启动」重新从 0 计。
MAX_WATCHDOG_RESTARTS = 3

#: 看门狗的巡检间隔（秒）。
WATCHDOG_POLL_SECONDS = 30

#: 任务状态的落盘位置（相对项目根目录）。
#:
#: 为什么要落盘：进度数字本身**从数据库推导**，重启不会丢；
#: 但「上次什么时候跑完的、跑了多少只、报了什么错」只存在于内存，
#: 进程一重启就变成空白——用户会以为"从来没跑过"。
#:
#: 放 JSON 文件而不是新建数据库表：这是一条"临时状态"，不值得为它做迁移；
#: 而且文件坏了最多丢一行提示，不会影响数据本身。
STATE_FILE = "logs/deepen_job.json"


@dataclass
class DeepenStatus:
    """补深任务的可展示状态（**全部可从数据库重建**，除 last_progress_at）。"""

    running: bool = False
    started_at: str | None = None
    last_progress_at: str | None = None
    finished_at: str | None = None
    message: str = ""
    error: str | None = None
    #: 上一次「点按钮」的结果回执（成功/被拒绝的原因）。
    #:
    #: 为什么需要它：点「继续补全扩池」被拒绝时（比如命令行正在跑），
    #: 原先只是重定向回 `?deepen=fail`，页面上**什么都不显示**——
    #: 用户会觉得"点了没反应"。这里把原因留到页面上看得见。
    action_message: str = ""
    action_ok: bool = False

    # 数据库推算出来的进度
    stocks_total: int = 0
    stocks_full: int = 0  # 已有 2018 年之前数据的（真补深完成的近似）
    stocks_recent_only: int = 0
    earliest_overall: str | None = None
    bars_total: int = 0
    db_size: str = ""
    pending: int = 0  # 还待补深的只数（按同一份判据算）

    def to_dict(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "started_at": self.started_at,
            "last_progress_at": self.last_progress_at,
            "finished_at": self.finished_at,
            "message": self.message,
            "error": self.error,
            "action_message": self.action_message,
            "action_ok": self.action_ok,
            "stocks_total": self.stocks_total,
            "stocks_full": self.stocks_full,
            "stocks_recent_only": self.stocks_recent_only,
            "earliest_overall": self.earliest_overall,
            "bars_total": self.bars_total,
            "db_size": self.db_size,
            "pending": self.pending,
            "percent": (
                round((self.stocks_total - self.pending) / self.stocks_total * 100, 1)
                if self.stocks_total
                else 0.0
            ),
            "stalled": self._stalled(),
        }

    def _stalled(self) -> bool:
        """是否长时间无进展（前端用来显示警告）。"""
        if not self.running or not self.last_progress_at:
            return False
        try:
            last = datetime.fromisoformat(self.last_progress_at)
        except ValueError:
            return False
        return (datetime.now(UTC) - last).total_seconds() > STALL_THRESHOLD_SECONDS

    def render_lines(self) -> list[str]:
        """给模板用的中文描述行。"""
        lines = [
            f"股票总数 {self.stocks_total} 只，仍待补深 {self.pending} 只"
            f"（{self.to_dict()['percent']}% 已完成）",
            f"日线合计 {self.bars_total:,} 行，数据库 {self.db_size}",
        ]
        if self.earliest_overall:
            lines.append(f"最早数据可追溯到 {self.earliest_overall}")
        if self.running:
            lines.append(f"任务运行中，最近一次进展：{_human_age(self.last_progress_at)}")
        elif self.finished_at:
            lines.append(f"上次完成于 {self.finished_at}")
        else:
            lines.append("当前没有运行中的补深任务")
        return lines


def _state_path() -> Path:
    """任务状态文件的绝对路径（项目根目录下的 logs/）。"""
    return Path(__file__).resolve().parent.parent.parent / STATE_FILE


def _save_state(status: DeepenStatus) -> None:
    """把任务状态落盘（失败不影响主流程）。"""
    try:
        path = _state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = status.to_dict()
        # 只落"人需要看到的"那几项，进度数字每次从库里重算，避免记录过期数字
        for key in ("stocks_total", "stocks_full", "stocks_recent_only",
                    "bars_total", "db_size", "percent", "pending", "stalled"):
            payload.pop(key, None)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as exc:  # noqa: BLE001 - 落盘失败不能影响任务
        logger.debug(f"写补深状态文件失败：{exc}")


def _load_state() -> DeepenStatus:
    """从磁盘恢复上次的任务状态（进程重启后仍能看到"上次完成于…"）。"""
    try:
        path = _state_path()
        if not path.exists():
            return DeepenStatus()
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 - 文件坏了就当没有
        logger.debug(f"读补深状态文件失败：{exc}")
        return DeepenStatus()

    status = DeepenStatus(
        running=False,  # 磁盘上的 running 一律不信：本进程没有线程在跑
        started_at=data.get("started_at"),
        last_progress_at=data.get("last_progress_at"),
        finished_at=data.get("finished_at"),
        message=data.get("message", "") or "",
        error=data.get("error"),
        action_message=data.get("action_message", "") or "",
        action_ok=bool(data.get("action_ok")),
    )
    # 磁盘上写着 running=True，但本进程没有对应线程：
    # 说明**上次是被强行终止的**（关机 / 任务管理器结束进程 / 崩溃）。
    # 如实告诉用户，而不是假装它还在跑或假装一切正常。
    if data.get("running"):
        status.message = (
            f"上次补深任务在 {data.get('last_progress_at') or '未知时间'} 之后中断"
            "（可能是关机或强制结束进程）。已完成的不会重做，可在命令行重新运行 afc deepen 接着跑。"
        )
        status.error = None
        status.finished_at = data.get("last_progress_at")
    return status


def _on_batch_progress(status: DeepenStatus) -> Any:
    """构造"**每只股票**更新心跳并落盘"的回调。

    为什么是逐只而不是逐批：一批 210 只 ≈ 50 分钟。逐批的心跳意味着
    页面每 50 分钟才收到一次更新——`stalled` 必然误报，
    而真正的卡死（实测整晚没动静）反而看不出来。
    """

    def _update(done: int, total: int, code: str = "") -> None:
        status.last_progress_at = datetime.now(UTC).isoformat(timespec="seconds")
        where = f"（当前 {code}）" if code else ""
        status.message = f"补深中：已处理 {done}/{total} 只{where}"
        _save_state(status)

    return _update


def _human_age(iso: str | None) -> str:
    """把 ISO 时间变成「3 分钟前」这种可读形式。"""
    if not iso:
        return "未知"
    try:
        then = datetime.fromisoformat(iso)
    except ValueError:
        return "未知"
    seconds = int((datetime.now(UTC) - then).total_seconds())
    if seconds < 60:
        return f"{seconds} 秒前"
    if seconds < 3600:
        return f"{seconds // 60} 分钟前"
    return f"{seconds // 3600} 小时前"


class DeepenJobRegistry:
    """进程内单例：管理唯一一个补深任务。

    跨进程互斥靠 advisory lock，不靠这里的标志位。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        #: 用户要求**整体停止**（「停止」按钮）。置位后不再重来。
        self._stop = threading.Event()
        #: 看门狗要求**中止当前这一轮**，随后自动重来。
        #: 与 `_stop` 分开：混用会让「自动重来」的文案配上「已停止」的行为。
        self._abort = threading.Event()
        # **从磁盘恢复上次状态**：进度数字虽然每次从库里重算，
        # 但"上次什么时候跑完的、跑了多少只、报了什么错"只在内存里，
        # 不恢复的话重启后页面会显示得像"从来没跑过"。
        self._state = _load_state()
        #: 跨进程互斥锁（与 CLI 的 `app.cli deepen` 共用同一把 PG 咨询锁）。
        #: 持锁连接必须活到任务结束，否则锁会被数据库自动释放。
        self._deepen_lock: DeepenLock | None = None

    # -- 对外接口 ---------------------------------------------------------

    def start(self, settings: AppSettings) -> tuple[bool, str]:
        """启动补深。返回 (是否成功启动, 说明文字)。"""
        with self._lock:
            from app.web.ops import local_task_conflict

            ops_busy = local_task_conflict()
            if ops_busy:
                self._state.action_message = ops_busy
                self._state.action_ok = False
                _save_state(self._state)
                return False, ops_busy
            if self._thread is not None and self._thread.is_alive():
                reason = "已经在跑补深任务了，等它跑完或先点「停止」。"
                self._state.action_message = reason
                self._state.action_ok = False
                _save_state(self._state)
                return False, reason
            lock = DeepenLock(settings)
            acquired, why = lock.acquire()
            if not acquired:
                self._state.action_message = why
                self._state.action_ok = False
                _save_state(self._state)
                return False, why
            self._deepen_lock = lock
            self._stop.clear()
            self._abort.clear()
            self._state = DeepenStatus(
                running=True,
                started_at=datetime.now(UTC).isoformat(timespec="seconds"),
                last_progress_at=datetime.now(UTC).isoformat(timespec="seconds"),
                message="已启动，正在向前回补全部历史……",
                action_message="已启动补深任务，可以关掉页面，任务在后台继续。",
                action_ok=True,
            )
            self._thread = threading.Thread(
                target=self._run, args=(settings,), name="deepen-job", daemon=True
            )
            _save_state(self._state)  # 落盘，页面刷新/服务重启后仍能看到"运行中"
            self._thread.start()
            return True, self._state.action_message

    def stop(self) -> tuple[bool, str]:
        """请求停止。**不会强杀线程**——它在下一只股票开始前退出。"""
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                reason = "没有正在运行的补深任务（可能是命令行在跑，那个不归本页面管）。"
                self._state.action_message = reason
                self._state.action_ok = False
                _save_state(self._state)
                return False, reason
            self._stop.set()
            # 同时置本轮中止：让阻塞中的这一轮尽快返回。
            # 主循环先看 _stop，所以不会因此触发"自动重来"。
            self._abort.set()
            self._state.message = "收到停止请求，正在跑完当前这一批后退出……"
            self._state.action_message = "已发送停止请求，会在当前这批跑完后停下。"
            self._state.action_ok = True
            _save_state(self._state)
            return True, self._state.action_message

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def status(self, settings: AppSettings) -> DeepenStatus:
        """返回状态。进度部分**每次从数据库重算**，所以重启后依然准确。"""
        status = self._state
        status.running = self.is_running()
        try:
            _fill_progress(status, settings)
        except Exception as exc:  # noqa: BLE001 - 进度查不出来不该让页面 500
            logger.warning(f"读取补深进度失败：{exc}")
        return status

    # -- 内部 -------------------------------------------------------------

    def _run(self, settings: AppSettings) -> None:
        """任务主体：带**自动重试**与**看门狗**的补深循环。

        保活设计（用户明确要求"加一下保活"）
        ------------------------------------
        补深要十几个小时，中途几乎一定会遇到断网 / DNS 抖动 / 数据源临时挂掉。
        如果一次异常就让任务死掉，用户第二天回来发现白等一晚——这是最糟的体验。

        三层保护：

            1. **逐只心跳**（`on_progress`）
               正常每只 10-30 秒回一次，页面能区分"跑得慢"和"卡死"。

            2. **整批异常自动重试**（本函数的 while）
               断网导致整批抛异常 -> 指数退避后重来。
               重试是**安全的**：补深幂等，已写的数据不会重复写坏，
               已打标记的不会重做。

            3. **看门狗**（`_watchdog`）
               心跳长时间不动 -> 判定卡死 -> 置 `_abort`（**只中止本轮**，
               不是用户那种整体停止）。因为 `netguard` 已把网络调用压到
               ~22 秒超时，阻塞最迟几十秒就会返回，回来看到 `_abort`
               就结束本轮，主循环清标志后**真的再跑一轮**，
               最多 `MAX_WATCHDOG_RESTARTS` 次。
               **没有超时保护的话这招无效**（线程永远出不来）。
               `_stop` 与 `_abort` 必须分开：共用一个标志时，
               循环条件 `while not _stop` 直接为假，"自动重来"永不可达。
        """
        from app.data.sync import deepen_stock_history

        watchdog = threading.Thread(
            target=self._watchdog, name="deepen-watchdog", daemon=True
        )
        watchdog.start()

        attempt = 0
        restarts = 0
        total_done = 0
        completed = False
        try:
            while not self._stop.is_set():
                try:
                    done, _ = deepen_stock_history(
                        settings,
                        target_start=FULL_HISTORY_START,
                        should_stop=lambda: self._stop.is_set() or self._abort.is_set(),
                        on_progress=_on_batch_progress(self._state),
                    )
                except Exception as exc:  # noqa: BLE001 - 整批异常要重试而不是放弃
                    message = f"{type(exc).__name__}: {exc}"
                    if self._abort.is_set() and not self._stop.is_set():
                        # 看门狗中止本轮时抛出的异常不是"网络失败"，
                        # 按卡死重来计数，别混进 MAX_AUTO_RETRIES。
                        if not self._restart_after_abort(restarts, message):
                            break
                        restarts += 1
                        continue
                    attempt += 1
                    logger.warning(
                        f"[Web 补深] 第 {attempt} 次整批异常：{message}"
                    )
                    if attempt >= MAX_AUTO_RETRIES:
                        self._state.error = message
                        self._state.message = (
                            f"连续 {attempt} 次整批失败，已停止自动重试。"
                            "请检查网络后在命令行重新运行 afc deepen 接着跑（已完成的不会重做）。"
                        )
                        return
                    backoff = RETRY_BACKOFF_SECONDS * (2 ** (attempt - 1))
                    self._state.message = (
                        f"遇到网络/数据源异常（{message}），"
                        f"{backoff} 秒后自动重试（第 {attempt}/{MAX_AUTO_RETRIES} 次）。"
                        "已完成的不会重做。"
                    )
                    self._state.error = None
                    self._state.last_progress_at = datetime.now(UTC).isoformat(
                        timespec="seconds"
                    )
                    _save_state(self._state)
                    # 用可中断的等待：用户点「停止」时不该再睡满退避时间
                    if self._stop.wait(backoff):
                        break
                    continue

                total_done += len(done)
                attempt = 0  # 有进展就重置重试计数
                self._state.last_progress_at = datetime.now(UTC).isoformat(
                    timespec="seconds"
                )

                if self._stop.is_set():
                    self._state.message = f"已停止，本次共处理 {total_done} 只。"
                    break
                if self._abort.is_set():
                    # 看门狗中止了本轮：真的再跑一轮（有界），不是"已停止"。
                    if not self._restart_after_abort(restarts):
                        break
                    restarts += 1
                    continue
                if not done:
                    completed = True
                    self._state.message = "全部标的已补深完毕，没有待处理的。"
                    break
                # 这一轮跑完了但还有剩余（正常分批结束）：
                # 继续 while，直到没有待办或用户叫停。
                self._state.message = (
                    f"本轮处理 {len(done)} 只（累计 {total_done} 只），继续下一轮……"
                )
                _save_state(self._state)

            # 只有**真的全部补深完毕**才重建标的池。
            # 卡死到上限退出时不能重建：那会把"没跑完"说成"补深完成"。
            if completed and total_done > 0:
                self._rebuild_universe(settings, total_done)
            logger.info(f"[Web 补深] 结束，本次处理 {total_done} 只")
        finally:
            self._state.running = False
            self._state.finished_at = datetime.now(UTC).isoformat(timespec="seconds")
            # 落盘：这样即使服务随后重启，页面也能显示"上次完成于…"
            _save_state(self._state)
            # 释放跨进程锁（与 CLI 共用同一把）
            lock, self._deepen_lock = self._deepen_lock, None
            if lock is not None:
                lock.release()

    def _rebuild_universe(self, settings: AppSettings, total_done: int) -> None:
        """补深完成后重建 `universe`。

        为什么必须自动做：`universe` 里的区间收益和「周期位置 pos_5y」
        都是**从 daily_bars 算出来的快照**。补深只是把原始数据拉长了，
        不重建的话，筛选器读到的还是旧的（2 年窗口的）位置——
        用户等十几个小时跑完，却看不到任何变化。
        """
        self._state.message = f"补深完成（{total_done} 只），正在重建标的池……"
        _save_state(self._state)
        try:
            from app.data.universe import sync_stock_universe_from_bars

            # 这里只关心「有没有抛异常」：重建是覆盖写，返回行数是受影响行数，
            # 拿它当成功判据会把"内容没变"误读成失败。
            sync_stock_universe_from_bars(settings)
            self._state.message = (
                f"补深完成（{total_done} 只），标的池已重建。"
                "可以去「交易计划」页看新的选股结果。"
            )
        except Exception as exc:  # noqa: BLE001 - 重建失败不该抹掉补深成果
            logger.exception("补深后重建标的池失败")
            self._state.message = f"补深完成（{total_done} 只），但重建标的池失败。"
            self._state.error = f"重建标的池失败：{type(exc).__name__}: {exc}"

    def _restart_after_abort(self, restarts: int, detail: str = "") -> bool:
        """看门狗中止本轮后决定是否重来。

        返回 True = 已清 `_abort`、可以继续下一轮；False = 到上限，该退出。
        到上限时文案不再承诺"自动重来"——承诺了却不做，比直说停了下更糟。
        """
        if restarts >= MAX_WATCHDOG_RESTARTS:
            self._state.error = detail or None
            self._state.message = (
                f"看门狗：已自动重来 {restarts} 次仍然卡住，停止重试。"
                "请检查网络/数据源后在命令行重新运行 afc deepen 接着跑"
                "（已完成的不会重做）。"
            )
            _save_state(self._state)
            return False
        self._abort.clear()
        # 心跳重置：否则看门狗下一轮巡检立刻又看到"很久没进展"，重复触发。
        self._state.last_progress_at = datetime.now(UTC).isoformat(timespec="seconds")
        self._state.message = (
            "看门狗：已中止卡住的那一轮，自动重来"
            f"（第 {restarts + 1}/{MAX_WATCHDOG_RESTARTS} 次，已完成的不会重做）。"
        )
        _save_state(self._state)
        return True

    def _watchdog(self) -> None:
        """看门狗：心跳长时间不动就判定卡死，置 `_abort` 让主循环中止本轮并重来。

        **只置 `_abort`，不置 `_stop`**：`_stop` 是用户「停止」按钮的标志，
        置它会让主循环条件直接为假，"自动重来"永远发生不了。
        本线程整场任务只起一个：触发后等主循环清标志再恢复巡检，
        这样重来后的每一轮同样受保护。
        """
        while not self._stop.is_set() and self.is_running():
            time.sleep(WATCHDOG_POLL_SECONDS)
            if not self.is_running() or self._stop.is_set():
                return
            if self._abort.is_set():
                # 已请求中止本轮，等主循环清标志并重新开跑，避免重复计数。
                continue
            last = self._state.last_progress_at
            if not last:
                continue
            try:
                age = (datetime.now(UTC) - datetime.fromisoformat(last)).total_seconds()
            except ValueError:
                continue
            if age < HANG_RESTART_SECONDS:
                continue
            logger.warning(
                f"[Web 补深] 看门狗：已经 {age:.0f} 秒没有心跳，"
                "判定卡死，中止本轮后自动重来"
            )
            self._state.message = (
                f"看门狗：已经 {int(age // 60)} 分钟没有进展，判定卡住；"
                "正在中止本轮并自动重来（已完成的不会重做）。"
            )
            _save_state(self._state)
            # 因为网络调用有 ~22 秒超时，阻塞中的线程最迟几十秒就会返回。
            self._abort.set()


def _fill_progress(status: DeepenStatus, settings: AppSettings) -> None:
    """从数据库算出真实进度（重启后依然准确）。

    判断「已完成」的判据踩过**两次**坑，这里是最终的版本
    ======================================================
    坑 1：用 `first_day > FULL_HISTORY_START(1990)` 当"待补深"——
        A 股最早的股票也是 1991 年上市，每只都晚于 1990，
        于是"待补深"永远是全部 5,233 只（`earliest_overall=1991-04-03`
        却显示 `recent_only=5233`）。

    坑 2（更严重）：换成 `first_day < SHORT_WINDOW_START(2024-10)` 当"已完成"——
        项目先后用过 **2024-10 / 2018 / 1990** 三个起点，
        所以"有 2024-10 之前的数据"**根本不能证明补深完成**。
        实测 5,233 只里有 4,213 只是被 **2018 那一轮**填的（起点正好 2018-01-02），
        按旧判据全被算成"已完成"，进度**虚报成 81.3%**，真实只有 0.8%。

    现在的判据（两条并集，代表"这只已经处理到位了"）：

        1. `first_day < FULL_HISTORY_PROOF_START(2018-01-01)`
           ——早于最早的那个起点，只可能是 1990 起点那次回填成功拿到的
        2. 有 `stock_deepen` 标记
           ——试过了；上市太晚拿不到更多，或已确认完成

    两者都没有 = 还没处理到 = 待补深。
    """
    from app.db import get_engine, read_df

    engine = get_engine(settings)
    frame = read_df(
        text(
            """
            WITH st AS (
                SELECT b.code,
                       min(b.trade_date) AS first_day,
                       count(*) AS bars
                FROM daily_bars b
                JOIN instruments i ON i.code = b.code AND i.asset_type = 'stock'
                WHERE i.status = 'active'
                  AND b.asset_type = 'stock'
                GROUP BY b.code
            ),
            marked AS (
                SELECT DISTINCT code
                FROM sync_state
                WHERE data_type = :marker
                  AND last_date <= :target
            )
            SELECT count(*) AS total,
                   count(*) FILTER (WHERE st.first_day < :proof_start) AS deep_enough,
                   count(*) FILTER (WHERE m.code IS NOT NULL) AS marked,
                   count(*) FILTER (WHERE st.first_day < :proof_start
                                       OR m.code IS NOT NULL) AS handled,
                   min(st.first_day) AS earliest,
                   sum(st.bars)::bigint AS bars
            FROM st
            LEFT JOIN marked m ON m.code = st.code
            """
        ),
        {
            "marker": DEEPEN_MARKER_TYPE,
            "target": FULL_HISTORY_START,
            "proof_start": FULL_HISTORY_PROOF_START,
        },
        engine=engine,
    )
    if frame is None or frame.empty:
        return
    row = frame.to_dict("records")[0]
    total = int(row.get("total") or 0)
    handled = int(row.get("handled") or 0)
    status.stocks_total = total
    status.stocks_full = handled
    status.stocks_recent_only = total - handled
    status.bars_total = int(row.get("bars") or 0)
    status.earliest_overall = (
        str(row.get("earliest")) if row.get("earliest") is not None else None
    )
    status.pending = status.stocks_recent_only

    size = read_df(
        text("SELECT pg_size_pretty(pg_database_size(current_database())) AS sz"), engine=engine
    )
    status.db_size = str(size.iloc[0]["sz"]) if not size.empty else ""


#: 进程内单例
deepen_jobs = DeepenJobRegistry()


__all__ = [
    "DEEPEN_BATCH",
    "SHORT_WINDOW_START",
    "STALL_THRESHOLD_SECONDS",
    "DeepenJobRegistry",
    "DeepenStatus",
    "deepen_jobs",
]
