"""模拟仓实验臂（sim lab）：一个实验 = 同窗口、同池、同资金的一组参数臂。

设计契约
--------
`docs/design/sim-experiment-lab.md`（§1 概念 / §2 表 / §3 运行器 / §4 统一评估 / §5 登记回放）。

为什么"臂就是账户"
------------------
臂**不新建一套撮合**。每个臂只是 `sim_account` 里的一行（kind='experiment'），
跑的时候交给 `SimRunner.run_backtest` 用生产同一套撮合（佣金/印花税/过户费/
滑点、整手、T+1、涨跌停、停牌）重放。这样"实验里的收益"和"生产看板上的收益"
出自同一段代码，不会出现两套引擎各算一遍、对不上的情况。

表由迁移 038 创建，本模块**只用裸 SQL**（不改 app/models.py），列名与设计文档逐字一致：
    sim_experiment / sim_experiment_arm / sim_arm_metrics

实验级默认值放在哪
------------------
`sim_experiment` 只有假设/KPI/判定规则/池/窗口/初始资金，**没有** strategy /
params / universe 三列，而这三项恰好是"一个实验的所有臂共享的默认值"。在不改迁移
的前提下，把它们编成一行机器可读标记写进 `notes` 末尾：

    __spec__: {"git_rev": "...", "params": {...}, "strategy": "trend-follow", "universe": [...]}

`add_arm` / `run_experiment` / `show_experiment` 再解析回来；人读的备注不受影响，
`show_experiment` 返回的 `notes` 已去掉这一行。

不变量（缺一个结论就不可信）
--------------------------
* 同一实验的所有臂：同窗口、同池（universe）、同初始资金——由实验行统一给出，臂不能覆盖。
* 评价只写 `sim_arm_metrics`，不写 config.yaml，不改进生产账户配置。
* 单臂失败单独捕获，记 status='failed' + 原因，不影响其他臂；只有 fail_fast 才整体中止。
* 预算（max_arms / max_seconds）**在两次臂之间**判定——单个臂跑到一半无法掐断，
  到点后剩余臂一律 status='skipped'。
"""

from __future__ import annotations

import copy
import json
import math
import statistics
import subprocess
import time
from bisect import bisect_right
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

import pandas as pd
from loguru import logger
from sqlalchemy import text

from app.analysis import admission, holdout, trials
from app.config import PROJECT_ROOT, AppSettings, SimAccountConfig
from app.db import fetch_all, get_engine
from app.sim import metrics as sim_metrics
from app.sim.runner import SimRunner

__all__ = [
    "ExperimentSpec",
    "add_arm",
    "create_experiment",
    "evaluate_experiment",
    "run_experiment",
    "show_experiment",
]

#: 默认 KPI：超额收益（与设计文档 §1 的判定口径一致）
DEFAULT_KPI = "excess_return"
#: 默认判定规则：DSR 过线 + 超额为正才算"优于基准"，否则只能记 observe
DEFAULT_DECISION_RULE = (
    "预登记：DSR >= 0.95 且窗口内超额为正才判定优于基准；"
    "样本不足或基准缺失一律只记 observe，不改生产配置"
)
#: notes 里机器可读标记的前缀
SPEC_PREFIX = "__spec__:"
#: 基准候选（设计 §4：000300，缺则 000905）
BENCHMARK_CODES: tuple[str, ...] = ("000300", "000905")
#: fail_reason 截断长度（列是 TEXT，不做硬限制，只防超长堆栈）
MAX_FAIL_REASON = 1000
#: 与 app.sim.metrics 同一口径
TRADING_DAYS_PER_YEAR = sim_metrics.TRADING_DAYS_PER_YEAR

# ---------------------------------------------------------------------------
# SQL（列名与 docs/design/sim-experiment-lab.md §2 逐字一致）
# ---------------------------------------------------------------------------

_EXPERIMENT_BY_ID_SQL = """
SELECT id, name, hypothesis, kpi, decision_rule, pool, window_start, window_end,
       initial_cash, status, sample_out, created_at, notes
FROM sim_experiment
WHERE id = :experiment_id
"""

#: 列表页用：实验 + 臂进度一次聚合（避免前端 N+1 查臂）
_EXPERIMENTS_SQL = """
SELECT e.id, e.name, e.hypothesis, e.kpi, e.decision_rule, e.pool,
       e.window_start, e.window_end, e.initial_cash, e.status, e.sample_out,
       e.created_at,
       COUNT(a.account_id) AS arms,
       COUNT(a.account_id) FILTER (WHERE a.status = 'done') AS arms_done,
       COUNT(a.account_id) FILTER (WHERE a.status = 'failed') AS arms_failed
FROM sim_experiment e
LEFT JOIN sim_experiment_arm a ON a.experiment_id = e.id
GROUP BY e.id
ORDER BY e.created_at DESC NULLS LAST, e.id DESC
LIMIT :limit
"""

_EXPERIMENT_INSERT_SQL = """
INSERT INTO sim_experiment
    (id, name, hypothesis, kpi, decision_rule, pool, window_start, window_end,
     initial_cash, status, sample_out, notes, created_at)
VALUES
    (:experiment_id, :name, :hypothesis, :kpi, :decision_rule, :pool,
     :window_start, :window_end, :initial_cash, 'draft', :sample_out, :notes, now())
"""

_ARMS_SQL = """
SELECT experiment_id, account_id, strategy, params_json, param_hash, overrides,
       status, fail_reason
FROM sim_experiment_arm
WHERE experiment_id = :experiment_id
ORDER BY account_id
"""

_ARM_BY_HASH_SQL = """
SELECT experiment_id, account_id, param_hash FROM sim_experiment_arm
WHERE experiment_id = :experiment_id AND param_hash = :param_hash
"""

_ARM_BY_ACCOUNT_SQL = """
SELECT experiment_id, account_id FROM sim_experiment_arm
WHERE account_id = :account_id
"""

_ARM_INSERT_SQL = """
INSERT INTO sim_experiment_arm
    (experiment_id, account_id, strategy, params_json, param_hash, overrides,
     status, fail_reason)
VALUES
    (:experiment_id, :account_id, :strategy, :params_json, :param_hash,
     CAST(:overrides AS JSONB), 'pending', NULL)
"""

_ARM_STATUS_SQL = """
UPDATE sim_experiment_arm
SET status = :status, fail_reason = :fail_reason
WHERE experiment_id = :experiment_id AND account_id = :account_id
"""

_EXPERIMENT_STATUS_SQL = """
UPDATE sim_experiment SET status = :status WHERE id = :experiment_id
"""

_ACCOUNT_BY_ID_SQL = """
SELECT id, kind, strategy, status FROM sim_account WHERE id = :account_id
"""

#: 建臂账户。ON CONFLICT 只修 kind：账户被引擎写过（或已被 reset 删掉重建）时
#: 绝不能覆盖 cash/equity/initial_cash，否则会篡改已有净值曲线。
_ACCOUNT_INSERT_SQL = """
INSERT INTO sim_account
    (id, name, strategy, initial_cash, cash, status, params_json, kind)
VALUES
    (:id, :name, :strategy, :initial_cash, :initial_cash, 'active', :params_json, 'experiment')
ON CONFLICT (id) DO UPDATE SET kind = 'experiment'
"""

_EQUITY_SQL = """
SELECT trade_date, equity, cash
FROM sim_equity
WHERE account_id = :account_id
  AND trade_date BETWEEN :window_start AND :window_end
ORDER BY trade_date
"""

_EQUITY_SERIES_SQL = """
SELECT trade_date, equity, cash
FROM sim_equity
WHERE account_id = :account_id
  AND trade_date BETWEEN :window_start AND :window_end
ORDER BY trade_date
"""

_TRADES_SQL = """
SELECT trade_date, side, amount, pnl, total_fee
FROM sim_trade
WHERE account_id = :account_id
  AND trade_date BETWEEN :window_start AND :window_end
ORDER BY trade_date
"""

_BENCHMARK_SQL = """
SELECT trade_date, close
FROM daily_bars
WHERE asset_type = 'index'
  AND code = :code
  AND trade_date BETWEEN :window_start AND :window_end
  AND close IS NOT NULL
ORDER BY trade_date
"""

_METRICS_BY_EXPERIMENT_SQL = """
SELECT account_id, experiment_id, window_start, window_end, total_return,
       annual_return, benchmark_return, excess_return, sharpe, dsr,
       max_drawdown, volatility, ir, win_rate, turnover, fee_ratio, trades,
       gap_days, computed_at
FROM sim_arm_metrics
WHERE experiment_id = :experiment_id
ORDER BY account_id
"""

#: sim_arm_metrics 的列顺序（写库时按这个顺序绑定参数）
_METRIC_FIELDS: tuple[str, ...] = (
    "account_id",
    "experiment_id",
    "window_start",
    "window_end",
    "total_return",
    "annual_return",
    "benchmark_return",
    "excess_return",
    "sharpe",
    "dsr",
    "max_drawdown",
    "volatility",
    "ir",
    "win_rate",
    "turnover",
    "fee_ratio",
    "trades",
    "gap_days",
)

_METRIC_UPSERT_SQL = (
    "INSERT INTO sim_arm_metrics ("
    + ", ".join(_METRIC_FIELDS)
    + ", computed_at) VALUES ("
    + ", ".join(f":{name}" for name in _METRIC_FIELDS)
    + ", now()) ON CONFLICT (account_id) DO UPDATE SET "
    + ", ".join(f"{name} = EXCLUDED.{name}" for name in _METRIC_FIELDS if name != "account_id")
    + ", computed_at = EXCLUDED.computed_at"
)

#: 预算/失败中止的说明（同时写进 arm.fail_reason 和返回值的 skipped.reason）
_STOP_REASONS: dict[str, str] = {
    "budget_max_arms": "预算 max_arms 到点，本臂未运行",
    "budget_max_seconds": "预算 max_seconds 到点，本臂未运行",
    "fail_fast": "fail_fast：前面的臂失败，本臂未运行",
}


# ---------------------------------------------------------------------------
# 公开数据结构
# ---------------------------------------------------------------------------


@dataclass
class ExperimentSpec:
    """一个实验的预登记信息（创建时一次落库，之后不再改）。

    前 8 个字段是 CLI / 调用方的稳定契约；后面几个带默认值的字段对应
    `sim_experiment` 的必填列（假设 / KPI / 判定规则 / 初始资金），
    不传就用默认值，不影响按位置构造前 8 个字段的代码。
    """

    key: str
    name: str
    strategy: str
    universe: list[str]
    params: dict[str, Any]
    start: date | str
    end: date | str
    notes: str = ""
    #: 初始资金；None = 用 settings.simulation.cash_per_strategy
    initial_cash: float | None = None
    #: 可证伪假设（sim_experiment.hypothesis NOT NULL）
    hypothesis: str = ""
    #: 判定 KPI（sim_experiment.kpi NOT NULL）
    kpi: str = DEFAULT_KPI
    #: 预先写死的判定规则（防止看到结果再改口径）
    decision_rule: str = DEFAULT_DECISION_RULE


# ---------------------------------------------------------------------------
# 公开 API
# ---------------------------------------------------------------------------


def create_experiment(settings: AppSettings, spec: ExperimentSpec) -> dict[str, Any]:
    """预登记一个实验，写 `sim_experiment`（status='draft'）。

    Args:
        settings: 应用配置（只读；初始资金缺省值取自 simulation.cash_per_strategy）。
        spec: 实验规格。start/end 接受 date 或 YYYY-MM-DD 字符串。

    Returns:
        {"experiment_id": ..., "status": "draft", ...}

    Raises:
        ValueError: 字段非法、窗口倒置、实验 id 已存在。
    """
    experiment_id = str(spec.key or "").strip()
    if not experiment_id:
        raise ValueError("实验 key 不能为空")
    if len(experiment_id) > 48:
        raise ValueError(f"实验 key 过长（{len(experiment_id)} > 48）：{experiment_id}")

    name = str(spec.name or "").strip() or experiment_id
    strategy = str(spec.strategy or "").strip()
    if not strategy:
        raise ValueError("strategy 不能为空（臂必须指向 registry 里的策略名）")

    start = _as_date(spec.start)
    end = _as_date(spec.end)
    if end <= start:
        raise ValueError(f"窗口非法：window_end({end}) 必须晚于 window_start({start})")

    universe = [str(code).strip() for code in (spec.universe or []) if str(code).strip()]
    initial_cash = (
        float(spec.initial_cash)
        if spec.initial_cash is not None
        else float(settings.simulation.cash_per_strategy)
    )
    if initial_cash <= 0:
        raise ValueError(f"初始资金必须为正：{initial_cash}")
    params = dict(spec.params or {})

    existing = _query(settings, _EXPERIMENT_BY_ID_SQL, {"experiment_id": experiment_id})
    if existing:
        raise ValueError(
            f"实验 {experiment_id} 已存在（status={existing[0].get('status')}）；"
            "换一个 key，或先看 show 再决定"
        )

    hypothesis = str(spec.hypothesis or "").strip() or (
        str(spec.notes or "").strip() or f"{name}：未填写可证伪假设"
    )
    kpi = str(spec.kpi or DEFAULT_KPI).strip()
    decision_rule = str(spec.decision_rule or DEFAULT_DECISION_RULE).strip()
    pool = "codes" if universe else "default"
    sample_out = bool(holdout.overlaps_holdout(start, end))
    spec_blob = {
        "strategy": strategy,
        "universe": universe,
        "params": params,
        "git_rev": _git_rev(),
    }
    notes = _encode_notes(spec.notes, spec_blob)

    _execute(
        settings,
        _EXPERIMENT_INSERT_SQL,
        {
            "experiment_id": experiment_id,
            "name": name[:128],
            "hypothesis": hypothesis,
            "kpi": kpi[:64],
            "decision_rule": decision_rule,
            "pool": pool,
            "window_start": start,
            "window_end": end,
            "initial_cash": initial_cash,
            "sample_out": sample_out,
            "notes": notes,
        },
    )
    logger.info(
        f"[实验臂] 登记实验 {experiment_id}（{start}~{end}，策略 {strategy}，"
        f"初始资金 {initial_cash:.2f}，{len(universe) or '默认'} 只标的）"
    )
    return {
        "experiment_id": experiment_id,
        "name": name,
        "strategy": strategy,
        "window": [start.isoformat(), end.isoformat()],
        "universe": universe,
        "params": params,
        "initial_cash": initial_cash,
        "pool": pool,
        "sample_out": sample_out,
        "status": "draft",
        "git_rev": spec_blob["git_rev"],
    }


def add_arm(settings: AppSettings, experiment_id: str, params: dict[str, Any]) -> dict[str, Any]:
    """给实验加一个参数臂：建 `sim_account`（kind='experiment'）+ `sim_experiment_arm`。

    臂参数 = 实验默认参数（创建时的 spec.params）叠加本次传入的差异；
    `param_hash` 按**叠加后的完整参数**算（复用 app.analysis.trials.param_hash），
    同实验内同 hash 重复添加直接报错——重跑同一个臂请用 run_experiment。

    Args:
        params: 本臂相对实验默认值的参数（可为空 dict，代表"默认参数臂"）。

    Returns:
        {"experiment_id", "account_id", "strategy", "param_hash", "params", ...}

    Raises:
        ValueError: 实验不存在、参数非法、同 hash 臂已存在、账户 id 被非实验账户占用。
    """
    if not isinstance(params, dict):
        raise ValueError("params 必须是 dict（臂参数快照）")

    experiment = _load_experiment(settings, experiment_id)
    spec_blob = _decode_spec(experiment.get("notes"))
    strategy = str(spec_blob.get("strategy") or "").strip()
    if not strategy:
        raise ValueError(
            f"实验 {experiment_id} 缺少 strategy（notes 里的 __spec__ 标记被改坏？）"
        )

    base_params = dict(spec_blob.get("params") or {})
    effective = {**base_params, **params}
    param_hash = trials.param_hash(effective)
    account_id = _arm_account_id(experiment_id, param_hash)

    duplicated = _query(
        settings,
        _ARM_BY_HASH_SQL,
        {"experiment_id": experiment_id, "param_hash": param_hash},
    )
    if duplicated:
        raise ValueError(
            f"实验 {experiment_id} 已有相同参数的臂 {duplicated[0].get('account_id')}"
            f"（param_hash={param_hash}）。重跑同一个臂请用 run_experiment"
        )

    occupied = _query(settings, _ARM_BY_ACCOUNT_SQL, {"account_id": account_id})
    if occupied:
        raise ValueError(
            f"账户 {account_id} 已被实验 {occupied[0].get('experiment_id')} 占用"
            "（8 位 hash 前缀冲突，换一个参数或换实验）"
        )

    existing_account = _query(settings, _ACCOUNT_BY_ID_SQL, {"account_id": account_id})
    if existing_account:
        kind = str(existing_account[0].get("kind") or "")
        if kind and kind != "experiment":
            raise ValueError(f"账户 {account_id} 已存在且 kind={kind}，拒绝覆盖生产账户")

    overrides = {"params": dict(params)}
    _execute(
        settings,
        _ARM_INSERT_SQL,
        {
            "experiment_id": experiment_id,
            "account_id": account_id,
            "strategy": strategy,
            "params_json": _json_dumps(effective),
            "param_hash": param_hash,
            "overrides": _json_dumps(overrides),
        },
    )
    _execute(
        settings,
        _ACCOUNT_INSERT_SQL,
        _account_row(experiment, account_id=account_id, strategy=strategy, params=effective),
    )
    logger.info(
        f"[实验臂] {experiment_id} 新增臂 {account_id}（策略 {strategy}，param_hash={param_hash}）"
    )
    return {
        "experiment_id": experiment_id,
        "account_id": account_id,
        "strategy": strategy,
        "param_hash": param_hash,
        "params": effective,
        "overrides": overrides,
        "initial_cash": float(experiment["initial_cash"]),
        "status": "pending",
    }


def run_experiment(
    settings: AppSettings,
    experiment_id: str,
    max_arms: int | None = None,
    max_seconds: int | None = None,
    fail_fast: bool = False,
) -> dict[str, Any]:
    """按实验窗口把还没 done 的臂逐个重放一遍。

    * 已 status='done' 的臂**跳过**（幂等：重跑不会让流水翻倍）。
    * 单臂异常单独捕获 → status='failed' + fail_reason，其他臂继续；fail_fast=True 才整体停。
    * max_arms / max_seconds 到点即停，剩余臂 status='skipped'，实验 status='aborted'。

    Returns:
        {"experiment_id", "status", "ran": [...], "skipped": [...], "stopped_by", ...}
    """
    experiment = _load_experiment(settings, experiment_id)
    arms = _load_arms(settings, experiment_id)
    if max_arms is not None and int(max_arms) < 0:
        raise ValueError(f"max_arms 不能为负数：{max_arms}")
    if max_seconds is not None and float(max_seconds) < 0:
        raise ValueError(f"max_seconds 不能为负数：{max_seconds}")

    window_start = experiment["window_start"]
    window_end = experiment["window_end"]
    initial_cash = float(experiment["initial_cash"])
    spec_blob = _decode_spec(experiment.get("notes"))
    universe = [str(code).strip() for code in (spec_blob.get("universe") or []) if str(code).strip()]
    if not universe:
        universe = [str(code) for code in settings.simulation.default_universe]

    started_at = time.monotonic()
    statuses = {str(arm["account_id"]): str(arm.get("status") or "pending") for arm in arms}
    ran: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    stopped_by: str | None = None
    run_count = 0
    notes: list[str] = []

    if not arms:
        notes.append("实验还没有臂：先用 add_arm 建臂，再 run（本函数不自动建臂）")
        return {
            "experiment_id": experiment_id,
            "status": str(experiment.get("status") or "draft"),
            "previous_status": str(experiment.get("status") or "draft"),
            "window": [window_start.isoformat(), window_end.isoformat()],
            "universe": universe,
            "initial_cash": initial_cash,
            "ran": ran,
            "skipped": skipped,
            "n_ran": 0,
            "n_skipped": 0,
            "n_failed": 0,
            "stopped_by": None,
            "elapsed_seconds": 0.0,
            "notes": notes,
        }

    previous_status = str(experiment.get("status") or "draft")
    if previous_status != "done":
        _set_experiment_status(settings, experiment_id, "running")

    for arm in arms:
        account_id = str(arm["account_id"])
        param_hash = str(arm.get("param_hash") or "")
        current = statuses.get(account_id, "pending")

        if current == "done":
            skipped.append(
                {
                    "account_id": account_id,
                    "param_hash": param_hash,
                    "reason": "已 done，幂等跳过",
                }
            )
            continue

        if stopped_by is None:
            if max_arms is not None and run_count >= int(max_arms):
                stopped_by = "budget_max_arms"
            elif max_seconds is not None and (time.monotonic() - started_at) >= float(max_seconds):
                stopped_by = "budget_max_seconds"
        if stopped_by is not None:
            reason = _STOP_REASONS[stopped_by]
            _write_arm_status(settings, experiment_id, account_id, "skipped", reason)
            statuses[account_id] = "skipped"
            skipped.append({"account_id": account_id, "param_hash": param_hash, "reason": reason})
            continue

        run_count += 1
        _write_arm_status(settings, experiment_id, account_id, "running", None)
        statuses[account_id] = "running"
        arm_started = time.monotonic()
        record: dict[str, Any] = {
            "account_id": account_id,
            "param_hash": param_hash,
            "strategy": str(arm.get("strategy") or ""),
        }

        try:
            report = _run_one_arm(
                settings,
                experiment=experiment,
                arm=arm,
                universe=universe,
            )
        except Exception as exc:  # noqa: BLE001 - 单臂失败不能拖垮整轮
            reason = f"{type(exc).__name__}: {exc}"[:MAX_FAIL_REASON]
            logger.warning(f"[实验臂] {account_id} 失败：{reason}")
            _ensure_arm_account(settings, experiment=experiment, arm=arm, params=_load_params_json(arm.get("params_json")))
            _write_arm_status(settings, experiment_id, account_id, "failed", reason)
            statuses[account_id] = "failed"
            record.update(
                status="failed",
                fail_reason=reason,
                seconds=round(time.monotonic() - arm_started, 3),
            )
            ran.append(record)
            if fail_fast:
                stopped_by = "fail_fast"
        else:
            _ensure_arm_account(settings, experiment=experiment, arm=arm, params=_load_params_json(arm.get("params_json")))
            # 臂跑通就登记进 trials.jsonl：不登记的话，新实验只是抬高了 FWER
            # 却没进 SR0 的分母（docs/design/sim-experiment-lab.md §5）。
            _record_arm_trial(
                experiment=experiment, arm=arm, account_id=account_id, report=report
            )
            _write_arm_status(settings, experiment_id, account_id, "done", None)
            statuses[account_id] = "done"
            record.update(
                status="done",
                seconds=round(time.monotonic() - arm_started, 3),
                report=report,
            )
            ran.append(record)

    if statuses and all(status == "done" for status in statuses.values()):
        final_status = "done"
    elif stopped_by is not None:
        final_status = "aborted"
    elif any(status == "failed" for status in statuses.values()):
        final_status = "running"
    else:
        final_status = "running"

    if final_status != previous_status:
        _set_experiment_status(settings, experiment_id, final_status)
    if final_status == "aborted" and stopped_by is not None:
        notes.append(f"本轮中止：{_STOP_REASONS[stopped_by]}（实验 status='aborted'）")
    if any(record["status"] == "failed" for record in ran) and stopped_by != "fail_fast":
        notes.append("有臂失败，已按失败原因单独记录；修复后重跑只会补跑未 done 的臂")
    if not ran:
        notes.append("本轮没有需要运行的臂（全部已 done）")

    logger.info(
        f"[实验臂] {experiment_id} 本轮运行 {len(ran)} 个臂、跳过 {len(skipped)} 个，"
        f"status={final_status}，用时 {round(time.monotonic() - started_at, 3)}s"
    )
    return {
        "experiment_id": experiment_id,
        "status": final_status,
        "previous_status": previous_status,
        "window": [window_start.isoformat(), window_end.isoformat()],
        "universe": universe,
        "initial_cash": initial_cash,
        "ran": ran,
        "skipped": skipped,
        "n_ran": len(ran),
        "n_skipped": len(skipped),
        "n_failed": sum(1 for record in ran if record["status"] == "failed"),
        "stopped_by": stopped_by,
        "elapsed_seconds": round(time.monotonic() - started_at, 3),
        "notes": notes,
    }


def evaluate_experiment(settings: AppSettings, experiment_id: str) -> dict[str, Any]:
    """对每个 done 臂做统一评估，写 `sim_arm_metrics`（account_id 冲突则覆盖）。

    口径（设计 §4，基础指标复用 app.sim.metrics，保证与生产看板同源）：
    * total/annual/sharpe/volatility/max_drawdown/win_rate/turnover/fee_ratio：
      直接取 `compute_metrics`（窗口内 sim_equity + sim_trade）。
    * benchmark_return：窗口内 daily_bars(asset_type='index') 同码 buy&hold，000300 缺则 000905；
      **基准缺失写 NULL**，绝不用 0 冒充（0 会被读成"没跑赢也没跑输"）。
    * excess_return = total_return - benchmark_return。
    * ir = mean(日超额)/std(日超额)*sqrt(252)（只对两段都有收盘价的相邻交易日）。
    * gap_days = 窗口内基准交易日数 − 该臂 sim_equity 的实际天数（估值缺口；基准缺失则 NULL）。
    * dsr：用 admission.three_state（与准入口径同一实现），
      family_size = 本实验全部臂数 + 历史 trials 条数（保守惩罚，见 _historical_trial_count）。

    Returns:
        {"arms": [...], "summary": {...}}；每个臂带 verdict/verdict_label/reasons（三态不落列）。
    """
    experiment = _load_experiment(settings, experiment_id)
    arms = _load_arms(settings, experiment_id)
    window_start = experiment["window_start"]
    window_end = experiment["window_end"]
    initial_cash = float(experiment["initial_cash"])

    benchmark = _load_benchmark(settings, window_start, window_end)
    n_historical = _historical_trial_count()
    family_size = n_historical + len(arms)

    prepared: list[dict[str, Any]] = []
    for arm in arms:
        account_id = str(arm["account_id"])
        status = str(arm.get("status") or "pending")
        entry: dict[str, Any] = {
            "arm": arm,
            "status": status,
            "curve": [],
            "trades": [],
            "perf": None,
            "reason": "",
        }
        if status != "done":
            entry["reason"] = f"臂状态 {status}，只评估 done 臂"
            prepared.append(entry)
            continue

        equity_rows = _query(
            settings,
            _EQUITY_SQL,
            {"account_id": account_id, "window_start": window_start, "window_end": window_end},
        )
        trade_rows = _query(
            settings,
            _TRADES_SQL,
            {"account_id": account_id, "window_start": window_start, "window_end": window_end},
        )
        curve = _normalise_curve(equity_rows)
        if not curve:
            entry["reason"] = "窗口内没有净值曲线（sim_equity 为空），无法计算指标"
            prepared.append(entry)
            continue

        curve_frame = pd.DataFrame(
            [{"trade_date": day, "equity": equity, "cash": cash} for day, equity, cash in curve]
        )
        trades_frame = pd.DataFrame(trade_rows) if trade_rows else None
        entry["curve"] = curve
        entry["trades"] = trade_rows
        entry["perf"] = sim_metrics.compute_metrics(
            account_id=account_id,
            strategy=str(arm.get("strategy") or ""),
            label=str(experiment.get("name") or experiment_id),
            equity_curve=curve_frame,
            trades=trades_frame,
            initial_cash=initial_cash,
            final_cash=curve[-1][2],
        )
        prepared.append(entry)

    sharpes = [
        float(entry["perf"].sharpe)
        for entry in prepared
        if entry["perf"] is not None and entry["perf"].sharpe is not None
    ]
    sharpe_sd = float(statistics.stdev(sharpes)) if len(sharpes) >= 2 else 0.0

    results: list[dict[str, Any]] = []
    for entry in prepared:
        arm = entry["arm"]
        account_id = str(arm["account_id"])
        record = {
            "account_id": account_id,
            "param_hash": str(arm.get("param_hash") or ""),
            "strategy": str(arm.get("strategy") or ""),
            "params": _load_params_json(arm.get("params_json")),
            "status": entry["status"],
            "evaluated": False,
            "metrics_written": False,
            "reason": entry["reason"],
            "window_start": window_start.isoformat(),
            "window_end": window_end.isoformat(),
            "first_date": None,
            "last_date": None,
            "days": 0,
            "trades": 0,
            "total_return": None,
            "annual_return": None,
            "benchmark_return": None,
            "excess_return": None,
            "sharpe": None,
            "volatility": None,
            "max_drawdown": None,
            "win_rate": None,
            "turnover": None,
            "fee_ratio": None,
            "ir": None,
            "ir_days": 0,
            "dsr": None,
            "sr0": None,
            "verdict": "insufficient",
            "verdict_label": "",
            "reasons": [],
            "n_years": 0.0,
            "gap_days": None,
            "benchmark_missing": benchmark is None,
        }
        if entry["perf"] is None:
            results.append(record)
            continue

        perf = entry["perf"]
        curve = entry["curve"]
        first_date = curve[0][0]
        last_date = curve[-1][0]
        benchmark_return = _benchmark_return(benchmark, first_date, last_date)
        excess_return = (
            perf.total_return - benchmark_return if benchmark_return is not None else None
        )
        ir, ir_days = _information_ratio(curve, benchmark)
        gap_days = _gap_days(benchmark, curve, window_start, window_end)
        n_years = len(curve) / TRADING_DAYS_PER_YEAR
        state = admission.three_state(
            sharpe=perf.sharpe,
            sharpe_sd=sharpe_sd,
            n_trials=family_size,
            n_years=n_years,
        )

        record.update(
            evaluated=True,
            first_date=first_date.isoformat(),
            last_date=last_date.isoformat(),
            days=len(curve),
            trades=int(perf.trade_count),
            total_return=_round(perf.total_return),
            annual_return=_round(perf.annual_return),
            benchmark_return=_round(benchmark_return),
            excess_return=_round(excess_return),
            sharpe=_round(perf.sharpe),
            volatility=_round(perf.volatility),
            max_drawdown=_round(perf.max_drawdown),
            win_rate=_round(perf.win_rate),
            turnover=_round(perf.turnover),
            fee_ratio=_round(perf.fee_ratio),
            ir=_round(ir),
            ir_days=ir_days,
            dsr=state.get("dsr"),
            sr0=state.get("sr0"),
            psr=state.get("psr"),
            dsr_applicable=bool(state.get("dsr_applicable", True)),
            max_dsr=state.get("max_dsr"),
            verdict=str(state.get("verdict") or "insufficient"),
            verdict_label=str(state.get("verdict_label") or ""),
            reasons=list(state.get("reasons") or []),
            n_years=round(n_years, 6),
            gap_days=gap_days,
        )

        _execute(
            settings,
            _METRIC_UPSERT_SQL,
            {
                "account_id": account_id,
                "experiment_id": experiment_id,
                "window_start": window_start,
                "window_end": window_end,
                "total_return": record["total_return"],
                "annual_return": record["annual_return"],
                "benchmark_return": record["benchmark_return"],
                "excess_return": record["excess_return"],
                "sharpe": record["sharpe"],
                "dsr": record["dsr"],
                "max_drawdown": record["max_drawdown"],
                "volatility": record["volatility"],
                "ir": record["ir"],
                "win_rate": record["win_rate"],
                "turnover": record["turnover"],
                "fee_ratio": record["fee_ratio"],
                "trades": record["trades"],
                "gap_days": record["gap_days"],
            },
        )
        record["metrics_written"] = True
        results.append(record)

    if benchmark is None:
        logger.warning(
            f"[实验臂] {experiment_id} 窗口内没有基准（{'/'.join(BENCHMARK_CODES)}），"
            "benchmark_return 与 gap_days 记 NULL，不判优"
        )

    return {
        "experiment_id": experiment_id,
        "arms": results,
        "summary": _summarise(
            experiment,
            arms=arms,
            results=results,
            benchmark=benchmark,
            family_size=family_size,
            n_historical=n_historical,
            sharpe_sd=sharpe_sd,
        ),
    }


def show_experiment(
    settings: AppSettings,
    experiment_id: str,
    *,
    include_equity: bool = True,
) -> dict[str, Any]:
    """只读快照：实验 + 臂 + 已写入的指标（+ 可选净值曲线）。

    不跑任何回测，也不写任何表——show 就是 show。
    """
    experiment = _load_experiment(settings, experiment_id)
    arms = _load_arms(settings, experiment_id)
    window_start = experiment["window_start"]
    window_end = experiment["window_end"]
    metric_rows = _query(
        settings, _METRICS_BY_EXPERIMENT_SQL, {"experiment_id": experiment_id}
    )
    metrics_by_account = {
        str(row["account_id"]): _normalise_metrics_row(row) for row in metric_rows
    }
    spec_blob = _decode_spec(experiment.get("notes"))

    out_arms: list[dict[str, Any]] = []
    for arm in arms:
        account_id = str(arm["account_id"])
        item: dict[str, Any] = {
            "account_id": account_id,
            "strategy": str(arm.get("strategy") or ""),
            "param_hash": str(arm.get("param_hash") or ""),
            "params": _load_params_json(arm.get("params_json")),
            "overrides": _load_json_field(arm.get("overrides")),
            "status": str(arm.get("status") or "pending"),
            "fail_reason": arm.get("fail_reason"),
            "metrics": metrics_by_account.get(account_id),
        }
        if include_equity:
            rows = _query(
                settings,
                _EQUITY_SERIES_SQL,
                {
                    "account_id": account_id,
                    "window_start": window_start,
                    "window_end": window_end,
                },
            )
            item["equity"] = [
                {"date": day.isoformat(), "equity": _round(equity)}
                for day, equity, _cash in _normalise_curve(rows)
            ]
        out_arms.append(item)

    evaluated = [item["metrics"] for item in out_arms if item["metrics"]]
    excess = [
        float(metric["excess_return"])
        for metric in evaluated
        if metric.get("excess_return") is not None
    ]
    returns = [
        float(metric["total_return"])
        for metric in evaluated
        if metric.get("total_return") is not None
    ]
    summary = {
        "n_arms": len(arms),
        "n_done": sum(1 for arm in out_arms if arm["status"] == "done"),
        "n_failed": sum(1 for arm in out_arms if arm["status"] == "failed"),
        "n_pending": sum(1 for arm in out_arms if arm["status"] == "pending"),
        "n_skipped": sum(1 for arm in out_arms if arm["status"] == "skipped"),
        "n_with_metrics": len(evaluated),
        "mean_total_return": _round(statistics.fmean(returns)) if returns else None,
        "mean_excess_return": _round(statistics.fmean(excess)) if excess else None,
        "best_arm": _metric_brief(
            max(evaluated, key=lambda metric: float(metric["total_return"]))
            if returns
            else None
        ),
        "max_gap_days": max(
            (int(metric["gap_days"]) for metric in evaluated if metric.get("gap_days") is not None),
            default=None,
        ),
    }

    experiment_view = {
        "experiment_id": str(experiment["id"]),
        "name": str(experiment.get("name") or ""),
        "hypothesis": str(experiment.get("hypothesis") or ""),
        "kpi": str(experiment.get("kpi") or ""),
        "decision_rule": str(experiment.get("decision_rule") or ""),
        "pool": str(experiment.get("pool") or ""),
        "window": [window_start.isoformat(), window_end.isoformat()],
        "initial_cash": float(experiment["initial_cash"]),
        "status": str(experiment.get("status") or "draft"),
        "sample_out": bool(experiment.get("sample_out")),
        "created_at": _iso(experiment.get("created_at")),
        "notes": _human_notes(experiment.get("notes")),
        "spec": spec_blob,
    }
    return {"experiment": experiment_view, "arms": out_arms, "summary": summary}


def list_experiments(settings: AppSettings, *, limit: int = 50) -> dict[str, Any]:
    """实验列表（含臂进度），只读聚合，不跑回测。

    臂进度用 LEFT JOIN 一次算出来；limit 夹在 1..200，列表页只关心最近几条。
    """
    safe_limit = max(1, min(int(limit), 200))
    rows = _query(settings, _EXPERIMENTS_SQL, {"limit": safe_limit})
    items = [
        {
            "experiment_id": str(row["id"]),
            "name": str(row.get("name") or ""),
            "hypothesis": str(row.get("hypothesis") or ""),
            "kpi": str(row.get("kpi") or ""),
            "decision_rule": str(row.get("decision_rule") or ""),
            "pool": str(row.get("pool") or ""),
            "window_start": _iso(row.get("window_start")),
            "window_end": _iso(row.get("window_end")),
            "initial_cash": _as_float(row.get("initial_cash")),
            "status": str(row.get("status") or "draft"),
            "sample_out": bool(row.get("sample_out")),
            "created_at": _iso(row.get("created_at")),
            "arms": int(row.get("arms") or 0),
            "arms_done": int(row.get("arms_done") or 0),
            "arms_failed": int(row.get("arms_failed") or 0),
        }
        for row in rows
    ]
    return {"items": items, "total": len(items), "limit": safe_limit}


# ---------------------------------------------------------------------------
# 数据库访问（单测替换这两层即可，不必连库）
# ---------------------------------------------------------------------------


def _query(
    settings: AppSettings, sql: str, params: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    """只读查询。"""
    return fetch_all(text(sql), dict(params or {}), engine=get_engine(settings))


def _execute(settings: AppSettings, sql: str, params: dict[str, Any] | None = None) -> int:
    """写操作，返回影响行数。"""
    engine = get_engine(settings)
    with engine.begin() as conn:
        result = conn.execute(text(sql), dict(params or {}))
        return int(result.rowcount or 0)


def _load_experiment(settings: AppSettings, experiment_id: str) -> dict[str, Any]:
    """读实验行并做类型归一。缺失即报错（不做隐式创建）。"""
    rows = _query(settings, _EXPERIMENT_BY_ID_SQL, {"experiment_id": str(experiment_id)})
    if not rows:
        raise ValueError(f"实验不存在：{experiment_id}")
    row = dict(rows[0])
    row["window_start"] = _as_date(row["window_start"])
    row["window_end"] = _as_date(row["window_end"])
    row["initial_cash"] = float(row["initial_cash"])
    row["sample_out"] = bool(row.get("sample_out"))
    row["notes"] = row.get("notes") or ""
    return row


def _load_arms(settings: AppSettings, experiment_id: str) -> list[dict[str, Any]]:
    """读实验的全部臂，按 account_id 排序（输出确定性）。"""
    return [dict(row) for row in _query(settings, _ARMS_SQL, {"experiment_id": str(experiment_id)})]


def _write_arm_status(
    settings: AppSettings,
    experiment_id: str,
    account_id: str,
    status: str,
    fail_reason: str | None,
) -> None:
    _execute(
        settings,
        _ARM_STATUS_SQL,
        {
            "status": status,
            "fail_reason": fail_reason,
            "experiment_id": experiment_id,
            "account_id": account_id,
        },
    )


def _set_experiment_status(settings: AppSettings, experiment_id: str, status: str) -> None:
    _execute(settings, _EXPERIMENT_STATUS_SQL, {"status": status, "experiment_id": experiment_id})


# ---------------------------------------------------------------------------
# 运行
# ---------------------------------------------------------------------------


def _build_runner(settings: AppSettings) -> SimRunner:
    """构造运行器（单测替换这一层就能完全离线跑）。"""
    return SimRunner(settings)


def _arm_settings(
    settings: AppSettings,
    *,
    account_id: str,
    strategy: str,
    params: dict[str, Any],
    universe: list[str],
    initial_cash: float,
    name: str,
) -> AppSettings:
    """把配置裁成"只含这一个实验臂"的副本。

    为什么必须裁：`SimRunner.accounts()` 会在配置账户之外**自动追加**
    E 条件单跟单账户和 D 消息面账户，而 `reset=True` 时 `reset_accounts()`
    按同一份名单删除。不裁掉它们，跑一个实验臂会把生产的 E/D 账户历史一起清空。
    """
    clone = copy.deepcopy(settings)
    sim = clone.simulation
    sim.enabled = True
    sim.accounts = [
        SimAccountConfig(
            id=account_id,
            name=name[:128],
            strategy=strategy,
            initial_cash=float(initial_cash),
            universe=list(universe),
            params=dict(params),
            enabled=True,
        )
    ]
    advice = getattr(sim, "advice_follow", None)
    if advice is not None:
        advice.enabled = False
    sim.news_event_account = None
    return clone


def _run_one_arm(
    settings: AppSettings,
    *,
    experiment: dict[str, Any],
    arm: dict[str, Any],
    universe: list[str],
) -> dict[str, Any]:
    """跑单个臂：复用生产撮合（run_backtest + reset），返回运行报告 dict。"""
    account_id = str(arm["account_id"])
    params = _load_params_json(arm.get("params_json"))
    arm_settings = _arm_settings(
        settings,
        account_id=account_id,
        strategy=str(arm.get("strategy") or ""),
        params=params,
        universe=universe,
        initial_cash=float(experiment["initial_cash"]),
        name=f"{experiment.get('name') or experiment.get('id')}#{str(arm.get('param_hash') or '')[:8]}",
    )
    runner = _build_runner(arm_settings)
    # run_backtest(reset=True) 只清本臂账户：settings 已被裁成单账户 + 关掉 E/D 追加。
    report = runner.run_backtest(
        start=experiment["window_start"],
        end=experiment["window_end"],
        persist=True,
        reset=True,
    )
    return report.to_dict() if hasattr(report, "to_dict") else {}


def _record_arm_trial(
    *,
    experiment: dict[str, Any],
    arm: dict[str, Any],
    account_id: str,
    report: dict[str, Any] | None,
) -> None:
    """把一个跑通的臂登记进 append-only 登记簿（kind=sim_experiment）。

    为什么必须登记：每多试一组参数，多重检验的族规模就大一分。实验臂不进
    ``trials.jsonl`` 的话，DSR 的 SR0 分母会系统性偏小，等于用「没记录」
    换来一个虚高的显著性。

    登记失败只记 warning，不拖垮整轮实验：实验数据本身已经落库，登记簿是
    旁路账本，不该让它把一次跑了几分钟的臂判成失败。
    """
    from app.analysis import trials as trials_mod

    metrics: dict[str, Any] = {}
    if isinstance(report, dict):
        for key in (
            "total_return",
            "annual_return",
            "max_drawdown",
            "sharpe",
            "trade_count",
            "final_value",
        ):
            if key in report:
                metrics[key] = report[key]
    try:
        trials_mod.record_trial(
            script="afc sim-lab run",
            kind=trials_mod.KIND_SIM_EXPERIMENT,
            family=str(arm.get("strategy") or ""),
            account=account_id,
            strategy=str(arm.get("strategy") or ""),
            params=_load_params_json(arm.get("params_json")),
            window=[str(experiment.get("window_start")), str(experiment.get("window_end"))],
            metrics=metrics,
            note=f"experiment={experiment.get('id')}",
        )
    except Exception as exc:  # noqa: BLE001 - 旁路账本不能拖垮实验
        logger.warning(f"[实验臂] {account_id} 进登记簿失败：{type(exc).__name__}: {exc}")


def _account_row(
    experiment: dict[str, Any],
    *,
    account_id: str,
    strategy: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    """sim_account 的一行（臂账户）。"""
    return {
        "id": account_id,
        "name": f"{experiment.get('name') or experiment.get('id')}#{account_id[-8:]}"[:128],
        "strategy": strategy,
        "initial_cash": float(experiment["initial_cash"]),
        "params_json": _json_dumps(params),
    }


def _ensure_arm_account(
    settings: AppSettings,
    *,
    experiment: dict[str, Any],
    arm: dict[str, Any],
    params: dict[str, Any],
) -> None:
    """跑完（或失败）后把臂账户补回来，并修正 kind='experiment'。

    `reset=True` 先 DELETE sim_account 再重建，而引擎写 sim_account 时**不带 kind 列**
    （models.py 里还没有这一列），落库后 kind 会退回迁移默认值。这里用
    INSERT ... ON CONFLICT DO UPDATE SET kind 修正，且**不动** cash/equity。
    失败只记日志：kind 标错不该让已经成功的臂变成 failed。
    """
    try:
        _execute(
            settings,
            _ACCOUNT_INSERT_SQL,
            _account_row(
                experiment,
                account_id=str(arm["account_id"]),
                strategy=str(arm.get("strategy") or ""),
                params=params,
            ),
        )
    except Exception as exc:  # noqa: BLE001 - 只影响看板归类，不影响净值
        logger.warning(f"[实验臂] 修正 {arm.get('account_id')} 的 kind 失败（不中断）：{exc}")


# ---------------------------------------------------------------------------
# 评估辅助
# ---------------------------------------------------------------------------


def _load_benchmark(
    settings: AppSettings, start: date, end: date
) -> dict[str, Any] | None:
    """取基准日线（buy&hold 用），000300 缺则 000905；都没有返回 None。"""
    for code in _benchmark_candidates(settings):
        rows = _query(
            settings,
            _BENCHMARK_SQL,
            {"code": code, "window_start": start, "window_end": end},
        )
        series = _benchmark_series(rows)
        if len(series["dates"]) >= 2:
            series["code"] = code
            return series
    return None


def _benchmark_candidates(settings: AppSettings) -> list[str]:
    """基准候选：配置里的 benchmark 优先，再按设计顺序补 000300/000905。"""
    configured = str(getattr(settings.simulation, "benchmark", "") or "").strip()
    out: list[str] = []
    for code in (configured, *BENCHMARK_CODES):
        if code and code not in out:
            out.append(code)
    return out


def _benchmark_series(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """把基准行整理成按日期升序、去重的序列。"""
    by_date: dict[date, float] = {}
    for row in rows:
        day = _as_date(row["trade_date"])
        close = _as_float(row.get("close"))
        if close is None:
            continue
        by_date[day] = close
    dates = sorted(by_date)
    return {
        "dates": dates,
        "closes": [by_date[day] for day in dates],
        "by_date": by_date,
    }


def _value_at(series: dict[str, Any], target: date) -> float | None:
    """取 target 当日或之前最近一个收盘价；早于序列首日则用首日（最近可得）。"""
    dates: list[date] = series["dates"]
    closes: list[float] = series["closes"]
    if not dates:
        return None
    index = bisect_right(dates, target) - 1
    if index < 0:
        index = 0
    return closes[index]


def _benchmark_return(
    benchmark: dict[str, Any] | None, first_date: date, last_date: date
) -> float | None:
    """同期 buy&hold 收益；基准缺失或价格非法返回 None（绝不返回 0）。"""
    if benchmark is None:
        return None
    first = _value_at(benchmark, first_date)
    last = _value_at(benchmark, last_date)
    if first is None or last is None or first <= 0:
        return None
    return last / first - 1.0


def _information_ratio(
    curve: list[tuple[date, float, float]], benchmark: dict[str, Any] | None
) -> tuple[float | None, int]:
    """信息比率 = mean(日超额)/std(日超额)*sqrt(252)；返回 (ir, 参与计算的日数)。"""
    if benchmark is None or len(curve) < 3:
        return None, 0
    by_date: dict[date, float] = benchmark["by_date"]
    excess: list[float] = []
    for (prev_day, prev_equity, _), (day, equity, _) in zip(curve, curve[1:], strict=False):
        if prev_equity <= 0:
            continue
        prev_close = by_date.get(prev_day)
        close = by_date.get(day)
        if not prev_close or not close:
            continue
        excess.append(
            (equity / prev_equity - 1.0) - (close / prev_close - 1.0)
        )
    if len(excess) < 2:
        return None, len(excess)
    spread = statistics.stdev(excess)
    if spread <= 0:
        return None, len(excess)
    return statistics.fmean(excess) / spread * math.sqrt(TRADING_DAYS_PER_YEAR), len(excess)


def _gap_days(
    benchmark: dict[str, Any] | None,
    curve: list[tuple[date, float, float]],
    window_start: date,
    window_end: date,
) -> int | None:
    """估值缺口天数：窗口内基准交易日中，该臂没有 sim_equity 的天数。

    基准缺失时返回 None——没有交易日历就不能把"0 天缺口"当成事实。
    """
    if benchmark is None:
        return None
    arm_days = {day for day, _equity, _cash in curve}
    expected = [day for day in benchmark["dates"] if window_start <= day <= window_end]
    return sum(1 for day in expected if day not in arm_days)


def _normalise_curve(rows: list[dict[str, Any]]) -> list[tuple[date, float, float]]:
    """sim_equity 行 → [(date, equity, cash)]，跳过权益缺失/非法的行。"""
    curve: list[tuple[date, float, float]] = []
    for row in rows:
        equity = _as_float(row.get("equity"))
        if equity is None:
            continue
        curve.append((_as_date(row["trade_date"]), equity, _as_float(row.get("cash")) or 0.0))
    curve.sort(key=lambda item: item[0])
    return curve


def _normalise_metrics_row(row: dict[str, Any]) -> dict[str, Any]:
    """sim_arm_metrics 行 → JSON 友好（Decimal→float、date→ISO）。"""
    out: dict[str, Any] = {}
    for key, value in row.items():
        if key in ("account_id", "experiment_id"):
            out[key] = None if value is None else str(value)
        elif isinstance(value, (date, datetime)):
            out[key] = _iso(value)
        elif key in ("trades", "gap_days"):
            out[key] = None if value is None else int(value)
        elif key in _METRIC_FIELDS:
            out[key] = _as_float(value)
        else:
            out[key] = value
    return out


def _summarise(
    experiment: dict[str, Any],
    *,
    arms: list[dict[str, Any]],
    results: list[dict[str, Any]],
    benchmark: dict[str, Any] | None,
    family_size: int,
    n_historical: int,
    sharpe_sd: float,
) -> dict[str, Any]:
    """评估汇总（臂间对比，不做跨实验合并）。"""
    evaluated = [record for record in results if record["evaluated"]]
    returns = [
        float(record["total_return"])
        for record in evaluated
        if record["total_return"] is not None
    ]
    excess = [
        float(record["excess_return"])
        for record in evaluated
        if record["excess_return"] is not None
    ]
    dsrs = [float(record["dsr"]) for record in evaluated if record["dsr"] is not None]
    gaps = [int(record["gap_days"]) for record in evaluated if record["gap_days"] is not None]
    verdicts: dict[str, int] = {}
    for record in evaluated:
        verdict = str(record["verdict"])
        verdicts[verdict] = verdicts.get(verdict, 0) + 1

    best = max(evaluated, key=lambda item: float(item["total_return"])) if returns else None
    worst = min(evaluated, key=lambda item: float(item["total_return"])) if returns else None
    return {
        "experiment_id": str(experiment.get("id") or ""),
        "name": str(experiment.get("name") or ""),
        "pool": str(experiment.get("pool") or ""),
        "status": str(experiment.get("status") or ""),
        "sample_out": bool(experiment.get("sample_out")),
        "window": [
            experiment["window_start"].isoformat(),
            experiment["window_end"].isoformat(),
        ],
        "n_arms": len(arms),
        "n_done": sum(1 for arm in arms if str(arm.get("status") or "") == "done"),
        "n_evaluated": len(evaluated),
        "n_benchmark_missing": sum(
            1 for record in evaluated if record["benchmark_return"] is None
        ),
        "n_gap_unknown": sum(1 for record in evaluated if record["gap_days"] is None),
        "benchmark_code": benchmark.get("code") if benchmark else None,
        "family_size": family_size,
        "n_historical_trials": n_historical,
        "sharpe_sd": round(sharpe_sd, 6),
        "dsr_threshold": admission.ACCEPT_DSR,
        "mean_total_return": _round(statistics.fmean(returns)) if returns else None,
        "median_total_return": _round(statistics.median(returns)) if returns else None,
        "mean_excess_return": _round(statistics.fmean(excess)) if excess else None,
        "mean_dsr": _round(statistics.fmean(dsrs)) if dsrs else None,
        "n_dsr_applicable": sum(1 for record in evaluated if record.get("dsr_applicable")),
        "best_arm": _arm_brief(best),
        "worst_arm": _arm_brief(worst),
        "verdicts": verdicts,
        "max_gap_days": max(gaps) if gaps else None,
    }


def _arm_brief(record: dict[str, Any] | None) -> dict[str, Any] | None:
    if not record:
        return None
    return {
        "account_id": record["account_id"],
        "param_hash": record["param_hash"],
        "total_return": record["total_return"],
        "excess_return": record["excess_return"],
        "dsr": record["dsr"],
        "verdict": record["verdict"],
    }


def _metric_brief(metric: dict[str, Any] | None) -> dict[str, Any] | None:
    """show 用的臂摘要（来自 sim_arm_metrics 行，不是评估结果）。"""
    if not metric:
        return None
    return {
        "account_id": metric.get("account_id"),
        "total_return": metric.get("total_return"),
        "excess_return": metric.get("excess_return"),
        "dsr": metric.get("dsr"),
    }


def _historical_trial_count() -> int:
    """历史 trials 条数（DSR 族规模的历史部分）。

    设计要"同族"历史试验数，但 trials.jsonl 没有实验族字段可精确过滤，
    因此取**全量条数**：多算历史只会让门槛更高（保守），不会把噪声当能力。
    读取失败按 0 处理并告警——登记簿坏了不该让评估整体崩掉。
    """
    try:
        return len(trials.load_trials())
    except Exception as exc:  # noqa: BLE001 - 登记簿读不出来时按 0
        logger.warning(f"[实验臂] 读取历史 trials 失败，family_size 只算本次臂数：{exc}")
        return 0


# ---------------------------------------------------------------------------
# 杂项
# ---------------------------------------------------------------------------


def _arm_account_id(experiment_id: str, param_hash: str) -> str:
    """臂账户 id = EXP-<exp>-<param_hash 前 8>。

    实验 id 自己已经带 EXP- 前缀时先剥掉，避免出现 EXP-EXP-；
    实验 id ≤ 48、hash 段 8 位，拼出来最长 57 位，不会超 sim_account.id 的 64。
    """
    short = str(experiment_id).strip()
    if short.upper().startswith("EXP-"):
        short = short[4:]
    return f"EXP-{short}-{param_hash[:8]}"


def _encode_notes(notes: str | None, spec_blob: dict[str, Any]) -> str:
    """人读备注 + 一行机器可读的 __spec__ 标记（sim_experiment 没有这些列）。"""
    marker = f"{SPEC_PREFIX} {_json_dumps(spec_blob)}"
    body = str(notes or "").strip()
    return f"{body}\n{marker}" if body else marker


def _decode_spec(notes: str | None) -> dict[str, Any]:
    """从 notes 里解析 __spec__ 标记；缺失/损坏返回空默认值（不抛）。"""
    out: dict[str, Any] = {"strategy": "", "universe": [], "params": {}, "git_rev": ""}
    for line in str(notes or "").splitlines():
        stripped = line.strip()
        if not stripped.startswith(SPEC_PREFIX):
            continue
        payload = stripped[len(SPEC_PREFIX) :].strip()
        try:
            data = json.loads(payload)
        except (json.JSONDecodeError, TypeError):
            logger.warning(f"[实验臂] notes 里的 __spec__ 标记无法解析：{payload[:80]}")
            continue
        if not isinstance(data, dict):
            continue
        if isinstance(data.get("strategy"), str):
            out["strategy"] = data["strategy"]
        if isinstance(data.get("universe"), list):
            out["universe"] = [str(code) for code in data["universe"]]
        if isinstance(data.get("params"), dict):
            out["params"] = data["params"]
        if isinstance(data.get("git_rev"), str):
            out["git_rev"] = data["git_rev"]
    return out


def _human_notes(notes: str | None) -> str:
    """去掉 __spec__ 标记后的备注（给人看）。"""
    lines = [
        line
        for line in str(notes or "").splitlines()
        if not line.strip().startswith(SPEC_PREFIX)
    ]
    return "\n".join(lines).strip()


def _load_params_json(raw: Any) -> dict[str, Any]:
    """解析臂的 params_json；坏数据按空参数处理并告警（不抛）。"""
    if isinstance(raw, dict):
        return dict(raw)
    value = str(raw or "").strip()
    if not value:
        return {}
    try:
        data = json.loads(value)
    except (json.JSONDecodeError, TypeError):
        logger.warning(f"[实验臂] params_json 不是合法 JSON，按空参数处理：{value[:80]}")
        return {}
    return data if isinstance(data, dict) else {}


def _load_json_field(raw: Any) -> Any:
    """JSONB 字段在不同驱动下可能是 dict 也可能是字符串。"""
    if raw is None or isinstance(raw, (dict, list)):
        return raw
    value = str(raw).strip()
    if not value:
        return None
    try:
        return json.loads(value)
    except (json.JSONDecodeError, TypeError):
        return value


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _as_date(value: Any) -> date:
    """date / datetime / 'YYYY-MM-DD' / 'YYYY-MM-DDTHH:MM' → date。"""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text_value = str(value or "").strip()
    try:
        return datetime.strptime(text_value[:10], "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError(f"无法解析日期 {value!r}（需要 YYYY-MM-DD）") from exc


def _as_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number:  # NaN
        return None
    return number


def _round(value: Any, digits: int = 6) -> float | None:
    """写 NUMERIC 前的收敛：None/NaN/±inf 一律 None（inf 写不进 NUMERIC）。"""
    number = _as_float(value)
    if number is None or number in (float("inf"), float("-inf")):
        return None
    return round(number, digits)


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return str(value)


def _git_rev() -> str:
    """当前 git 短版本（设计 §3.2 要求记进 notes 便于复现）；失败返回空串。"""
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return completed.stdout.strip() if completed.returncode == 0 else ""
