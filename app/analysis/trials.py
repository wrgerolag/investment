"""参数试验登记簿（append-only JSONL）。

为什么需要它
------------
选参的"族规模"必须是**累计**的：单轮 27 组只是第一次扫描，walk-forward 每折
还会再扫 27 组，历史修复过程中还跑过别的参数试验。只拿单轮 27 当 N，会系统性
低估多重检验的严重程度。

设计要点
--------
* 追加写、按 ``trial_id`` 去重，重复运行同一个扫描不会把 N 吹大；
* 区分三类记录：

  - ``param_trial``：真正消耗了"参数搜索自由度"的一次回测；
  - ``evaluation``：用既定参数做的评估，不计入族规模；
  - ``family_estimate``：历史上有、但当时没登记的试验，按整族补一个估计值。

* ``family_estimate`` 只在**该族没有任何已枚举试验**时才计入，避免与后续
  补登记的明细重复计数。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_TRIALS_PATH = ROOT / "data" / "trials.jsonl"

KIND_PARAM_TRIAL = "param_trial"
KIND_EVALUATION = "evaluation"
KIND_FAMILY_ESTIMATE = "family_estimate"
#: 模拟仓实验臂（docs/design/sim-experiment-lab.md §5）；必须计入族规模，否则新增的
#: 实验会继续抬高 FWER 而不进 SR0 分母，等于自欺。
KIND_SIM_EXPERIMENT = "sim_experiment"


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def make_trial_id(
    *,
    script: str,
    kind: str,
    family: str,
    account: str,
    strategy: str,
    params: dict[str, Any] | None,
    window: Iterable[str] | None,
) -> str:
    raw = _canonical(
        {
            "script": script,
            "kind": kind,
            "family": family,
            "account": account,
            "strategy": strategy,
            "params": params or {},
            "window": list(window or []),
        }
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def param_hash(params: dict[str, Any] | None) -> str:
    return hashlib.sha256(_canonical(params or {}).encode("utf-8")).hexdigest()[:16]


def load_trials(path: Path | None = None) -> list[dict[str, Any]]:
    """读取登记簿；同一 ``trial_id`` 只保留最后一条（容错手改/重复追加）。"""
    target = Path(path) if path else DEFAULT_TRIALS_PATH
    if not target.is_file():
        return []
    rows: dict[str, dict[str, Any]] = {}
    for line in target.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if row.get("trial_id"):
            rows[row["trial_id"]] = row
    return list(rows.values())


def _append(row: dict[str, Any], path: Path | None) -> None:
    target = Path(path) if path else DEFAULT_TRIALS_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")


def record_trial(
    *,
    script: str,
    kind: str,
    family: str,
    account: str,
    strategy: str,
    params: dict[str, Any] | None,
    window: Iterable[str] | None,
    metrics: dict[str, Any] | None = None,
    n_obs: int | None = None,
    note: str = "",
    path: Path | None = None,
) -> tuple[dict[str, Any], bool]:
    """登记一次试验；返回 ``(row, created)``。已存在则原样返回旧行。"""
    trial_id = make_trial_id(
        script=script,
        kind=kind,
        family=family,
        account=account,
        strategy=strategy,
        params=params,
        window=window,
    )
    for existing in load_trials(path):
        if existing["trial_id"] == trial_id:
            return existing, False
    row = {
        "trial_id": trial_id,
        "recorded_at": datetime.now().isoformat(timespec="seconds"),
        "script": script,
        "kind": kind,
        "family": family,
        "account": account,
        "strategy": strategy,
        "params": params or {},
        "param_hash": param_hash(params),
        "window": list(window or []),
        "n_obs": n_obs,
        "metrics": metrics or {},
        "note": note,
    }
    _append(row, path)
    return row, True


def record_scan(
    records: Iterable[dict[str, Any]],
    *,
    family: str,
    script: str = "validate_strategies.py",
    path: Path | None = None,
) -> int:
    """把一次敏感性扫描的全部档位登记为 ``param_trial``，返回新增条数。"""
    created = 0
    for item in records:
        _, is_new = record_trial(
            script=script,
            kind=KIND_PARAM_TRIAL,
            family=family,
            account=str(item.get("account") or ""),
            strategy=str(item.get("strategy") or ""),
            params={str(item.get("param")): item.get("value")},
            window=item.get("window"),
            metrics={
                "total_return": item.get("total_return"),
                "annual_return": item.get("annual_return"),
                "max_drawdown": item.get("max_drawdown"),
                "sharpe": item.get("sharpe"),
                "trades": item.get("trades"),
            },
            note="参数敏感性扫描",
            path=path,
        )
        created += int(is_new)
    return created


def record_family_estimate(
    *,
    family: str,
    count: int,
    source: str,
    note: str = "",
    path: Path | None = None,
) -> tuple[dict[str, Any], bool]:
    """补登历史上未逐条记录的整族试验数（例如旧 walk-forward 的 4 折 × 27 组）。"""
    trial_id = make_trial_id(
        script=source,
        kind=KIND_FAMILY_ESTIMATE,
        family=family,
        account="",
        strategy="",
        params={"count": count},
        window=None,
    )
    for existing in load_trials(path):
        if existing["trial_id"] == trial_id:
            return existing, False
    row = {
        "trial_id": trial_id,
        "recorded_at": datetime.now().isoformat(timespec="seconds"),
        "script": source,
        "kind": KIND_FAMILY_ESTIMATE,
        "family": family,
        "account": "",
        "strategy": "",
        "params": {"count": count},
        "param_hash": "",
        "window": [],
        "n_obs": None,
        "metrics": {},
        "estimated_count": count,
        "note": note,
    }
    _append(row, path)
    return row, True


def family_breakdown(path: Path | None = None) -> dict[str, dict[str, int]]:
    """按族汇总：已枚举条数、是否含估计值、计入族规模的数量。"""
    rows = load_trials(path)
    out: dict[str, dict[str, int]] = {}
    for row in rows:
        # sim_experiment 也必须计入：新增实验臂会抬高 FWER，不进分母就是自欺（设计 §5.2）
        if row.get("kind") not in (KIND_PARAM_TRIAL, KIND_SIM_EXPERIMENT):
            continue
        bucket = out.setdefault(row["family"], {"enumerated": 0, "estimated": 0, "counted": 0})
        bucket["enumerated"] += 1
        bucket["counted"] += 1
    for row in rows:
        if row.get("kind") != KIND_FAMILY_ESTIMATE:
            continue
        bucket = out.setdefault(row["family"], {"enumerated": 0, "estimated": 0, "counted": 0})
        bucket["estimated"] += int(row.get("estimated_count") or 0)
        if bucket["enumerated"] == 0:
            bucket["counted"] += int(row.get("estimated_count") or 0)
    return out


def cumulative_family_size(path: Path | None = None) -> dict[str, Any]:
    """累计族规模：已枚举的 param_trial + 无明细族的估计值。

    这是多重检验里的 N，**不是**单轮扫描的 27。
    """
    rows = load_trials(path)
    enumerated = [r for r in rows if r.get("kind") in (KIND_PARAM_TRIAL, KIND_SIM_EXPERIMENT)]
    estimates = [r for r in rows if r.get("kind") == KIND_FAMILY_ESTIMATE]
    families_with_detail = {r["family"] for r in enumerated}
    estimated_only = sum(
        int(r.get("estimated_count") or 0)
        for r in estimates
        if r["family"] not in families_with_detail
    )
    return {
        "n_enumerated": len(enumerated),
        "n_estimated_only": estimated_only,
        "n_total": len(enumerated) + estimated_only,
        "n_families": len(families_with_detail | {r["family"] for r in estimates}),
        "families": family_breakdown(path),
    }
