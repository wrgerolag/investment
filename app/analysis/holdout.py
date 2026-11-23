"""样本外 holdout 冻结与越界拦截（A 阶段）。

三段切分（**写死在代码里**，不从 config / 命令行读）：

=========  ======================  ============================================
区间       日期                    用途
=========  ======================  ============================================
TRAIN      2020-01-02 ~ 2022-12-31  选参 / 训练
DEV        2023-01-02 ~ 2024-12-31  开发验证（可反复看，但已不是干净样本外）
HOLDOUT    2025-01-01 ~ 2026-10-15  只评估一次；每次访问写日志并盖章
=========  ======================  ============================================

约束靠代码，不靠自觉：

* :func:`guard_range` 只要与 holdout 有交集就抛 :class:`HoldoutViolation`；
* 显式 ``allow_holdout=True`` 才放行，并把 caller / purpose / 区间 / 时间 /
  参数 hash 追加到 ``data/holdout_access.log``，返回值里带短盖章；
* :func:`ensure_train_only` 供主选参流程调用，区间越出 TRAIN 直接报错；
* :func:`freeze_params` / :func:`verify_params` 用 canonical JSON 的 sha256
  锁住 ``selected_params.json``，参数被改但没重新冻结会被发现。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from datetime import date, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]

TRAIN_START = date(2020, 1, 2)
TRAIN_END = date(2022, 12, 31)
DEV_START = date(2023, 1, 2)
DEV_END = date(2024, 12, 31)
HOLDOUT_START = date(2025, 1, 1)
HOLDOUT_END = date(2026, 10, 15)

TRAIN = (TRAIN_START, TRAIN_END)
DEV = (DEV_START, DEV_END)
HOLDOUT = (HOLDOUT_START, HOLDOUT_END)

ACCESS_LOG_PATH = ROOT / "data" / "holdout_access.log"
PARAMS_LOCK_PATH = ROOT / "data" / "selected_params.lock.json"


class HoldoutViolation(RuntimeError):
    """未盖章访问 holdout 区间，或选参区间越出 TRAIN。"""


class ParamsDrift(RuntimeError):
    """参数 hash 与冻结锁不一致（参数被改但没重新冻结）。"""


def overlaps_holdout(start: date, end: date) -> bool:
    """区间 [start, end] 是否与 holdout 有交集（含边界）。"""
    return start <= HOLDOUT_END and end >= HOLDOUT_START


def guard_range(
    start: date,
    end: date,
    *,
    allow_holdout: bool = False,
    purpose: str = "",
    caller: str = "",
    params: Mapping[str, Any] | None = None,
    log_path: Path | None = None,
) -> dict[str, Any]:
    """访问区间前的守卫：越界即报错，显式放行则写日志 + 盖章。

    Returns:
        含 ``holdout_overlap`` / ``stamp`` / ``log`` 的记录；不重叠时
        ``holdout_overlap=False``，不写日志。

    Raises:
        HoldoutViolation: 区间与 holdout 重叠且 ``allow_holdout=False``。
    """
    if end < start:
        raise ValueError(f"区间起止颠倒：{start} > {end}")
    overlap = overlaps_holdout(start, end)
    record: dict[str, Any] = {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "holdout_overlap": overlap,
        "holdout_window": [HOLDOUT_START.isoformat(), HOLDOUT_END.isoformat()],
        "purpose": purpose,
        "caller": caller,
    }
    if not overlap:
        return record

    if not allow_holdout:
        raise HoldoutViolation(
            f"区间 {start}~{end} 与 holdout {HOLDOUT_START}~{HOLDOUT_END} 重叠。"
            "训练/选参只能用 TRAIN；确需评估样本外请显式盖章"
            "（allow_holdout=True 或 --eval-holdout）。"
        )

    now = datetime.now().astimezone()
    params_digest = params_hash(params) if params else None
    stamp_source = f"{caller}|{purpose}|{record['start']}|{record['end']}|{now.isoformat()}|{params_digest}"
    record.update(
        {
            "allowed": True,
            "at": now.isoformat(timespec="seconds"),
            "params_hash": params_digest,
            "stamp": hashlib.sha256(stamp_source.encode("utf-8")).hexdigest()[:16],
        }
    )
    target = Path(log_path or ACCESS_LOG_PATH)
    target.parent.mkdir(parents=True, exist_ok=True)
    record["log"] = str(target)
    with target.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
    return record


def count_holdout_accesses(log_path: Path | None = None) -> int:
    """历史 holdout 访问次数（用于提示「已不是干净样本外」）。"""
    target = Path(log_path or ACCESS_LOG_PATH)
    if not target.is_file():
        return 0
    return sum(1 for line in target.read_text(encoding="utf-8").splitlines() if line.strip())


def ensure_train_only(start: date, end: date, *, caller: str = "") -> None:
    """选参窗口必须落在 TRAIN 内；越出即报错（不看 holdout 也要拦）。"""
    if start < TRAIN_START or end > TRAIN_END:
        raise HoldoutViolation(
            f"选参区间 {start}~{end} 越出 TRAIN {TRAIN_START}~{TRAIN_END}"
            f"（caller={caller or '-'}）。训练/选参只能用 TRAIN 段。"
        )


def params_hash(params: Mapping[str, Any]) -> str:
    """参数 dict 的 canonical JSON sha256（键排序、紧凑分隔符）。"""
    canonical = json.dumps(params, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _read_lock(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def freeze_params(
    params: Mapping[str, Any],
    *,
    path: Path | None = None,
    note: str = "",
    force: bool = False,
) -> dict[str, Any]:
    """把参数 hash 写进锁文件；已有锁且 hash 不同时默认拒绝覆盖。

    ``force=True`` 才允许重写，并在锁里保留 ``previous_sha256`` 便于追溯。
    """
    digest = params_hash(params)
    target = Path(path or PARAMS_LOCK_PATH)
    existing = _read_lock(target)
    if existing and existing.get("sha256") == digest:
        return existing
    if existing and not force:
        raise ParamsDrift(
            f"参数与冻结锁不一致：现有 {str(existing.get('sha256'))[:16]}…，"
            f"本次 {digest[:16]}…。若确认参数变更是有意的，用 --refreeze-params 重新冻结。"
        )
    payload: dict[str, Any] = {
        "sha256": digest,
        "frozen_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "note": note,
        "n_accounts": len(params),
        "accounts": sorted(str(key) for key in params),
    }
    if existing and existing.get("sha256") != digest:
        payload["previous_sha256"] = existing.get("sha256")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


def verify_params(params: Mapping[str, Any], *, path: Path | None = None) -> str:
    """校验参数与冻结锁一致，返回 hash；缺锁或不一致抛 :class:`ParamsDrift`。"""
    target = Path(path or PARAMS_LOCK_PATH)
    existing = _read_lock(target)
    if not existing:
        raise ParamsDrift(f"未找到参数冻结锁 {target}，先用 --freeze-only 生成。")
    digest = params_hash(params)
    if existing.get("sha256") != digest:
        raise ParamsDrift(
            f"参数已被改动但未重新冻结：锁 {str(existing.get('sha256'))[:16]}…，"
            f"当前 {digest[:16]}…（锁文件 {target}）。"
        )
    return digest
