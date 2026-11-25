"""手动操作的后台执行器：同一时刻只跑一个动作，前端轮询状态。"""

from __future__ import annotations

import logging
import threading
import traceback
import uuid
from collections.abc import Callable
from datetime import datetime
from typing import Any

logger = logging.getLogger(__name__)


class ActionBusy(RuntimeError):
    """已有动作在跑。"""


class ActionJob:
    """一次只跑一个手动动作。

    为什么单线程：这些动作会写 daily_bars / sim_* / trade_plan，并发跑会互相踩
    （比如补数正在写行情、模拟仓同时在读）。宁可让用户排队等，也不造脏数据。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state: dict[str, Any] = {
            "job_id": None,
            "key": None,
            "label": None,
            "state": "idle",
            "started_at": None,
            "finished_at": None,
            "params": {},
            "result": None,
            "error": None,
        }

    # -- 查询 ---------------------------------------------------------------

    def status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state)

    # -- 执行 ---------------------------------------------------------------

    def start(
        self,
        key: str,
        label: str,
        func: Callable[[dict[str, Any]], dict[str, Any]],
        *,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if self._state["state"] == "running":
                raise ActionBusy(
                    f"已有动作在跑（{self._state.get('label')}），等它结束再发起"
                )
            job_id = uuid.uuid4().hex[:12]
            self._state = {
                "job_id": job_id,
                "key": key,
                "label": label,
                "state": "running",
                "started_at": datetime.now().isoformat(timespec="seconds"),
                "finished_at": None,
                "params": dict(params or {}),
                "result": None,
                "error": None,
            }
        thread = threading.Thread(
            target=self._run, args=(job_id, key, func, dict(params or {})), name=f"action-{key}", daemon=True
        )
        thread.start()
        return self.status()

    def _run(
        self,
        job_id: str,
        key: str,
        func: Callable[[dict[str, Any]], dict[str, Any]],
        params: dict[str, Any],
    ) -> None:
        try:
            result = func(params)
            state = "done"
            error = None
        except Exception as exc:  # noqa: BLE001
            logger.exception("[操作台] %s 失败", key)
            result = None
            state = "error"
            error = f"{type(exc).__name__}: {exc}"
            traceback.print_exc()
        with self._lock:
            if self._state.get("job_id") != job_id:
                return
            self._state.update(
                {
                    "state": state,
                    "finished_at": datetime.now().isoformat(timespec="seconds"),
                    "result": result,
                    "error": error,
                }
            )


action_job = ActionJob()

__all__ = ["ActionBusy", "ActionJob", "action_job"]
