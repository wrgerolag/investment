"""调度器开关：让页面能看见「它到底在不在跑」，并能启停。

为什么需要单独的控制器
----------------------
调度器原来是 Web 启动时顺手拉起的（`schedule.enabled=true` 才有），
页面上只能看配置里的时间点，**看不到进程内到底有没有在跑**。用户这台机器
的进程会随会话结束终止，不显示"已停止"就会误以为数据在自动更新。

这里把调度器实例收进模块级单例：
* `autostart()`：Web 启动时按配置自动拉起（行为与以前一致）；
* `start()/stop()`：页面按钮手动启停；
* `status()`：运行状态 + 每个任务的下次执行时间 + 最近执行记录。

执行记录用 APScheduler 的监听器写入 `logs/scheduler_runs.json`，
记录「计划时间 / 实际开始 / 成功或失败 / 迟到多少秒」。
"""

from __future__ import annotations

import json
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from loguru import logger

ROOT = Path(__file__).resolve().parents[2]
HISTORY_PATH = ROOT / "logs" / "scheduler_runs.json"
HISTORY_LIMIT = 40

_lock = threading.RLock()
_scheduler: Any = None
_source: str = ""
_started_at: str | None = None
_autostart_done = False


# ---------------------------------------------------------------------------
# 执行记录
# ---------------------------------------------------------------------------


def _read_history() -> list[dict[str, Any]]:
    try:
        raw = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
        return raw if isinstance(raw, list) else []
    except FileNotFoundError:
        return []
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"读取调度器执行记录失败：{exc}")
        return []


def _append_history(entry: dict[str, Any]) -> None:
    rows = _read_history()
    rows.insert(0, entry)
    rows = rows[:HISTORY_LIMIT]
    try:
        HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = HISTORY_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(HISTORY_PATH)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"写入调度器执行记录失败：{exc}")


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    try:
        return value.isoformat(timespec="seconds")
    except Exception:  # noqa: BLE001
        return str(value)


def _on_executed(event: Any) -> None:
    delay = None
    try:
        delay = int((event.scheduled_run_time - datetime.now(event.scheduled_run_time.tzinfo)).total_seconds() * -1)
    except Exception:  # noqa: BLE001
        delay = None
    retval = event.retval
    _append_history(
        {
            "job_id": event.job_id,
            "name": getattr(event, "job_id", ""),
            "scheduled_at": _iso(event.scheduled_run_time),
            "started_at": _iso(datetime.now()),
            "status": "ok",
            "late_seconds": delay,
            "result": str(retval)[:300] if retval is not None else "",
            "skip_reason": str(retval.get("skipped") or "")[:300] if isinstance(retval, dict) else "",
            "error": None,
        }
    )


def _on_error(event: Any) -> None:
    _append_history(
        {
            "job_id": event.job_id,
            "name": event.job_id,
            "scheduled_at": _iso(event.scheduled_run_time),
            "started_at": _iso(datetime.now()),
            "status": "failed",
            "late_seconds": None,
            "result": "",
            "error": f"{type(event.exception).__name__}: {event.exception}"[:300],
        }
    )


def _on_missed(event: Any) -> None:
    _append_history(
        {
            "job_id": event.job_id,
            "name": event.job_id,
            "scheduled_at": _iso(event.scheduled_run_time),
            "started_at": None,
            "status": "missed",
            "late_seconds": None,
            "result": "",
            "error": "到点未执行（进程当时不在或错过容忍窗口）",
        }
    )


def _attach_listeners(scheduler: Any) -> None:
    from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_EXECUTED, EVENT_JOB_MISSED

    scheduler.add_listener(_on_executed, EVENT_JOB_EXECUTED)
    scheduler.add_listener(_on_error, EVENT_JOB_ERROR)
    scheduler.add_listener(_on_missed, EVENT_JOB_MISSED)


# ---------------------------------------------------------------------------
# 启停
# ---------------------------------------------------------------------------


def start(settings: Any, *, source: str = "page", run_backfill: bool = False) -> tuple[bool, str]:
    """启动进程内调度器。返回 (是否成功, 给用户看的一句话)。"""
    global _scheduler, _source, _started_at
    with _lock:
        if _scheduler is not None and getattr(_scheduler, "running", False):
            return False, "调度器已经在运行，不需要重复启动。"
        try:
            import threading as _threading

            from app.scheduler.jobs import build_scheduler, job_startup_backfill

            scheduler = build_scheduler(settings, background=True)
            _attach_listeners(scheduler)
            if run_backfill:
                _threading.Thread(
                    target=job_startup_backfill, args=(settings,), name="scheduler-backfill", daemon=True
                ).start()
            scheduler.start()
            _scheduler = scheduler
            _source = source
            _started_at = datetime.now().isoformat(timespec="seconds")
            logger.success(f"调度器已启动（来源：{source}）")
            return True, "调度器已启动：下一个任务时点会按配置自动执行。"
        except Exception as exc:  # noqa: BLE001 - 起不来要给人看原因
            logger.warning(f"调度器启动失败：{exc}")
            return False, f"调度器启动失败：{type(exc).__name__}: {exc}"


def autostart(settings: Any) -> Any:
    """Web 启动时调用：按配置启用内置调度器（与旧行为一致）。"""
    global _autostart_done
    with _lock:
        _autostart_done = True
    if not getattr(settings.schedule, "enabled", False):
        logger.info("schedule.enabled=false，Web 不启动内置调度器（计划不会自动更新）")
        return None
    ok, message = start(settings, source="web", run_backfill=True)
    if ok:
        return _scheduler
    logger.warning(message)
    return None


def stop() -> tuple[bool, str]:
    global _scheduler, _source, _started_at
    with _lock:
        if _scheduler is None or not getattr(_scheduler, "running", False):
            return False, "调度器当前没有在运行。"
        try:
            _scheduler.shutdown(wait=False)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"停止调度器失败：{exc}")
            return False, f"停止调度器失败：{type(exc).__name__}: {exc}"
        finally:
            _scheduler = None
            _source = ""
            _started_at = None
        logger.info("调度器已手动停止（数据不会再自动更新）")
        return True, "调度器已停止：行情、模拟仓、计划都不会再自动更新。"


def shutdown() -> None:
    """Web 退出时静默关闭。"""
    global _scheduler
    with _lock:
        if _scheduler is not None and getattr(_scheduler, "running", False):
            try:
                _scheduler.shutdown(wait=False)
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"退出时停止调度器出错：{exc}")
        _scheduler = None


# ---------------------------------------------------------------------------
# 状态
# ---------------------------------------------------------------------------


def status(settings: Any) -> dict[str, Any]:
    """给页面看的调度器状态（运行中/已停止、任务清单、最近执行）。"""
    with _lock:
        scheduler = _scheduler
        running = bool(scheduler is not None and getattr(scheduler, "running", False))
        jobs: list[dict[str, Any]] = []
        if running:
            for job in scheduler.get_jobs():
                jobs.append(
                    {
                        "id": job.id,
                        "name": job.name,
                        "next_run": _iso(getattr(job, "next_run_time", None)),
                    }
                )
            jobs.sort(key=lambda item: item.get("next_run") or "9999")
        recent = _read_history()[:12]
        return {
            "running": running,
            "configured_enabled": bool(getattr(settings.schedule, "enabled", False)),
            "source": _source if running else "",
            "started_at": _started_at if running else None,
            "jobs": jobs,
            "recent": recent,
            "schedule": _schedule_rows(settings),
            "last_run": recent[0] if recent else None,
            "note": "调度器跑在 Web 进程里：关掉 Web 或结束进程，它就会停止。",
        }


def _schedule_rows(settings: Any) -> list[Any]:
    try:
        from app.scheduler import describe_schedule

        return describe_schedule(settings) or []
    except Exception:  # noqa: BLE001
        return []
