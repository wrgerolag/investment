"""模拟仓实验（R8）的 REST 出口。

三条设计取舍：
1. run 是长任务（一轮回测几秒到几分钟），走后台线程 + 轮询，不在请求里同步等；
   浏览器请求超时会让人以为失败，而库里其实已经跑完了。
2. evaluate 只读已写入的指标做计算，几毫秒级，同步返回。
3. 明细不返回净值曲线（include_equity=False），列表与详情页都用不到。
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.web.api import fail, ok
from app.web.api_pages import _internal_error, _settings
from app.web.lab_job import lab_job

router = APIRouter(prefix="/api", tags=["lab"])


@router.get("/sim/lab/experiments")
def lab_experiments(request: Request, limit: int = 50) -> JSONResponse:
    """实验列表 + 臂进度（只读，不跑回测）。"""
    settings = _settings(request)
    try:
        from app.sim import lab

        return ok(lab.list_experiments(settings, limit=limit))
    except Exception as error:  # noqa: BLE001
        return _internal_error("sim.lab.experiments", error)


@router.get("/sim/lab/run/status")
def lab_run_status(request: Request) -> JSONResponse:
    """后台运行器状态（前端轮询这个）。"""
    return ok(lab_job.status())


@router.get("/sim/lab/experiments/{experiment_id}")
def lab_experiment(request: Request, experiment_id: str) -> JSONResponse:
    """实验明细：实验 + 臂 + 已写入指标（不含净值曲线）。"""
    settings = _settings(request)
    try:
        from app.sim import lab

        return ok(lab.show_experiment(settings, experiment_id, include_equity=False))
    except ValueError as error:
        return fail(404, "experiment_not_found", str(error))
    except Exception as error:  # noqa: BLE001
        return _internal_error("sim.lab.experiment", error)


@router.post("/sim/lab/experiments/{experiment_id}/run")
def lab_run(
    request: Request,
    experiment_id: str,
    max_arms: int | None = None,
    max_seconds: int | None = None,
    fail_fast: bool = False,
) -> JSONResponse:
    """后台跑实验（幂等：已 done 的臂会跳过）。"""
    settings = _settings(request)
    if max_arms is not None and max_arms < 1:
        return fail(400, "invalid_max_arms", "max_arms 必须大于 0")
    if max_seconds is not None and max_seconds < 1:
        return fail(400, "invalid_max_seconds", "max_seconds 必须大于 0")
    try:
        from app.sim import lab

        # 先确认实验存在：不存在时别把线程启起来，再让前端轮询到一条空 error
        lab.show_experiment(settings, experiment_id, include_equity=False)
        snapshot = lab_job.start(
            settings,
            experiment_id,
            max_arms=max_arms,
            max_seconds=max_seconds,
            fail_fast=fail_fast,
        )
        return ok(snapshot, meta={"experiment_id": experiment_id})
    except ValueError as error:
        return fail(404, "experiment_not_found", str(error))
    except RuntimeError as error:
        return fail(409, "lab_busy", str(error))
    except Exception as error:  # noqa: BLE001
        return _internal_error("sim.lab.run", error)


@router.post("/sim/lab/experiments/{experiment_id}/evaluate")
def lab_evaluate(request: Request, experiment_id: str) -> JSONResponse:
    """按已写入指标做三态判定与 DSR（不跑回测）。"""
    settings = _settings(request)
    try:
        from app.sim import lab

        return ok(lab.evaluate_experiment(settings, experiment_id))
    except ValueError as error:
        return fail(404, "experiment_not_found", str(error))
    except Exception as error:  # noqa: BLE001
        return _internal_error("sim.lab.evaluate", error)
