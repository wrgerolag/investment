"""模拟仓实验的一次性后台运行器（R8）。

只做一件事：把一个实验的臂丢到后台线程跑，前端轮询状态。
单例：同一时间只允许一个实验在跑——回测会抢 CPU 与数据库连接，
并发跑多个实验只会让两边都慢，还让 max_seconds 失去意义。
"""

from __future__ import annotations

import threading
from datetime import datetime
from typing import Any

from loguru import logger

from app.config import AppSettings


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class LabJob:
    """进程内单例后台任务。状态只在内存里，重启即清空（实验本身已落库，不丢）。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._state: dict[str, Any] = {
            "running": False,
            "experiment_id": None,
            "started_at": None,
            "finished_at": None,
            "result": None,
            "error": None,
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state)

    def start(
        self,
        settings: AppSettings,
        experiment_id: str,
        *,
        max_arms: int | None = None,
        max_seconds: int | None = None,
        fail_fast: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            if self._state["running"]:
                raise RuntimeError(f"实验已在运行：{self._state['experiment_id']}")
            self._state = {
                "running": True,
                "experiment_id": experiment_id,
                "started_at": _now_iso(),
                "finished_at": None,
                "result": None,
                "error": None,
            }
            thread = threading.Thread(
                target=self._run,
                args=(settings, experiment_id),
                kwargs={
                    "max_arms": max_arms,
                    "max_seconds": max_seconds,
                    "fail_fast": fail_fast,
                },
                name=f"sim-lab-{experiment_id}",
                daemon=True,
            )
            self._thread = thread
            thread.start()
            return dict(self._state)

    def _run(
        self,
        settings: AppSettings,
        experiment_id: str,
        *,
        max_arms: int | None,
        max_seconds: int | None,
        fail_fast: bool,
    ) -> None:
        from app.sim import lab

        try:
            result = lab.run_experiment(
                settings,
                experiment_id,
                max_arms=max_arms,
                max_seconds=max_seconds,
                fail_fast=fail_fast,
            )
        except Exception as error:  # noqa: BLE001
            logger.warning(f"模拟仓实验运行失败 {experiment_id}: {error}")
            with self._lock:
                self._state.update(
                    {"running": False, "finished_at": _now_iso(), "error": str(error)}
                )
            return
        with self._lock:
            self._state.update(
                {"running": False, "finished_at": _now_iso(), "result": result}
            )


#: 进程级单例（web 进程内共享）
lab_job = LabJob()
