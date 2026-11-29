"""组合回测的一次性后台运行器（Web 页面用）。

与 lab_job 同样的取舍：回测是分钟级长任务，走后台线程 + 前端轮询，
不在请求里同步等。进程内单例，同一时间只允许一个回测在跑——回测会
抢 CPU 与数据库连接，并发只会让两边都变慢。

运行结果直接落库（bt_run / bt_equity / bt_trade），所以进程重启丢的
只是「正在跑的那一次」，已完成的历史都在库里。
"""

from __future__ import annotations

import threading
from datetime import date, datetime
from typing import Any

from loguru import logger

from app.config import AppSettings


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class BtJob:
    """进程内单例后台回测任务。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._state: dict[str, Any] = {
            "running": False,
            "name": None,
            "policy": None,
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
        *,
        start: date,
        end: date,
        policy: str,
        params: dict[str, Any] | None = None,
        cash: float = 1_000_000.0,
        benchmark: str = "510300",
        name: str = "",
        participation: float = 0.05,
        etf_plan_defaults: bool = False, allow_holdout: bool = False, purpose: str = "",
    ) -> dict[str, Any]:
        from app.analysis.etf_plan import DEFAULT_PARAMS, DEFAULT_POLICY
        from app.bt.research import validate_request

        with self._lock:
            if self._state["running"]:
                raise RuntimeError(f"已有回测在运行：{self._state['name']}")
            if params is not None and not isinstance(params, dict):
                raise ValueError("策略参数须为 JSON 对象")
            if etf_plan_defaults:
                policy = DEFAULT_POLICY
                params = {**DEFAULT_PARAMS, **(params or {})}
            access = validate_request(start, end, cash=cash, policy=policy, params=params or {},
                                      participation=participation, caller="Web 组合回测",
                                      allow_holdout=allow_holdout, purpose=purpose)
            self._state = {
                "running": True,
                "name": name or policy,
                "policy": policy,
                "started_at": _now_iso(),
                "finished_at": None,
                "result": None,
                "error": None,
            }
            thread = threading.Thread(
                target=self._run,
                args=(settings,),
                kwargs={
                    "start": start,
                    "end": end,
                    "policy": policy,
                    "params": params,
                    "cash": cash,
                    "benchmark": benchmark,
                    "name": name,
                    "participation": participation,
                    "conditional": etf_plan_defaults, "access": access,
                },
                name="bt-run",
                daemon=True,
            )
            self._thread = thread
            thread.start()
            return dict(self._state)

    def _run(
        self,
        settings: AppSettings,
        *,
        start: date,
        end: date,
        policy: str,
        params: dict[str, Any] | None,
        cash: float,
        benchmark: str,
        name: str,
        participation: float,
        conditional: bool,
        access: dict,
    ) -> None:
        from app.bt.engine import run_backtest
        from app.bt.research import register_result

        try:
            result = run_backtest(
                settings,
                cash=cash,
                start=start,
                end=end,
                policy=policy,
                params=params or None,
                benchmark=benchmark,
                name=name,
                participation=participation,
                costs=settings.trading.to_cost_settings(), conditional=conditional,
            )
            register_result(result, policy, params or {}, access, caller="Web 组合回测")
        except Exception as error:  # noqa: BLE001
            logger.warning(f"组合回测失败 {policy} {start}~{end}: {error}")
            with self._lock:
                self._state.update({"running": False, "finished_at": _now_iso(), "error": str(error)})
            return
        with self._lock:
            self._state.update({"running": False, "finished_at": _now_iso(), "result": result.as_dict()})


#: 进程级单例（web 进程内共享）
bt_job = BtJob()
