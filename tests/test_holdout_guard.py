"""holdout 冻结：越界拦截 / 访问日志盖章 / 参数 hash 漂移 / walk-forward 不越界。

约束：不连数据库、不跑回测；只验证守卫与冻结逻辑本身。
"""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import date
from pathlib import Path

import pytest

from app.analysis.holdout import (
    DEV_END,
    HOLDOUT_END,
    HOLDOUT_START,
    TRAIN_END,
    TRAIN_START,
    HoldoutViolation,
    ParamsDrift,
    ensure_train_only,
    freeze_params,
    guard_range,
    overlaps_holdout,
    params_hash,
    verify_params,
)

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"


def _load_validate_module():
    name = "validate_strategies"
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / "validate_strategies.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# 区间守卫：越界即报错，显式放行才写日志
# ---------------------------------------------------------------------------


def test_overlap_detection() -> None:
    assert overlaps_holdout(HOLDOUT_START, HOLDOUT_END)
    assert overlaps_holdout(date(2024, 12, 31), date(2025, 1, 2))  # 只压到边界也算
    assert not overlaps_holdout(date(2023, 1, 1), DEV_END)
    assert not overlaps_holdout(date(2019, 1, 1), TRAIN_END)


def test_guard_blocks_holdout_by_default(tmp_path: Path) -> None:
    log = tmp_path / "access.log"
    with pytest.raises(HoldoutViolation):
        guard_range(HOLDOUT_START, HOLDOUT_END, log_path=log, purpose="test")
    assert not log.exists(), "被拦截的访问不应留下日志"


def test_guard_allows_train_and_dev_without_log(tmp_path: Path) -> None:
    log = tmp_path / "access.log"
    train = guard_range(TRAIN_START, TRAIN_END, log_path=log, purpose="train")
    dev = guard_range(date(2023, 1, 2), DEV_END, log_path=log, purpose="dev")
    assert train["holdout_overlap"] is False
    assert dev["holdout_overlap"] is False
    assert not log.exists()


def test_guard_stamps_and_logs_when_allowed(tmp_path: Path) -> None:
    log = tmp_path / "access.log"
    params = {"A": {"slow_window": 150}}
    record = guard_range(
        HOLDOUT_START,
        HOLDOUT_END,
        allow_holdout=True,
        purpose="holdout 单次评估",
        caller="pytest",
        params=params,
        log_path=log,
    )
    assert record["allowed"] is True
    assert record["holdout_overlap"] is True
    assert record["stamp"] and len(record["stamp"]) == 16
    assert record["params_hash"] == params_hash(params)
    assert log.exists()
    lines = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 1
    assert lines[0]["caller"] == "pytest"
    assert lines[0]["stamp"] == record["stamp"]


def test_ensure_train_only_rejects_dev() -> None:
    ensure_train_only(TRAIN_START, TRAIN_END, caller="pytest")  # 不抛
    with pytest.raises(HoldoutViolation):
        ensure_train_only(date(2023, 1, 2), date(2023, 12, 31), caller="pytest")
    with pytest.raises(HoldoutViolation):
        ensure_train_only(date(2019, 1, 2), TRAIN_END, caller="pytest")


# ---------------------------------------------------------------------------
# 参数冻结：hash 稳定 + 漂移可发现
# ---------------------------------------------------------------------------


def test_params_hash_is_order_insensitive() -> None:
    assert params_hash({"a": 1, "b": 2}) == params_hash({"b": 2, "a": 1})
    assert params_hash({"a": 1}) != params_hash({"a": 2})


def test_freeze_and_verify_roundtrip(tmp_path: Path) -> None:
    lock = tmp_path / "params.lock.json"
    params = {"A": {"slow_window": 150}, "B": {"vol_window": 60}}
    frozen = freeze_params(params, path=lock, note="pytest")
    assert (tmp_path / "params.lock.json").exists()
    assert frozen["sha256"] == params_hash(params)
    assert verify_params(params, path=lock) == params_hash(params)


def test_param_drift_detected(tmp_path: Path) -> None:
    lock = tmp_path / "params.lock.json"
    params = {"A": {"slow_window": 150}}
    freeze_params(params, path=lock)
    with pytest.raises(ParamsDrift):
        verify_params({"A": {"slow_window": 120}}, path=lock)


def test_missing_lock_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ParamsDrift):
        verify_params({"A": {"slow_window": 150}}, path=tmp_path / "absent.json")


def test_freeze_refuses_silent_overwrite(tmp_path: Path) -> None:
    lock = tmp_path / "params.lock.json"
    freeze_params({"A": {"slow_window": 150}}, path=lock)
    with pytest.raises(ParamsDrift):
        freeze_params({"A": {"slow_window": 120}}, path=lock)
    forced = freeze_params({"A": {"slow_window": 120}}, path=lock, force=True, note="changes")
    assert forced["previous_sha256"] == params_hash({"A": {"slow_window": 150}})


# ---------------------------------------------------------------------------
# 脚本常量与 walk-forward：默认不得触碰 holdout
# ---------------------------------------------------------------------------


def test_valid_window_ends_before_holdout() -> None:
    module = _load_validate_module()
    assert module.VALID[1] < HOLDOUT_START
    assert module.VALID[1] == DEV_END


def test_walk_forward_excludes_holdout() -> None:
    module = _load_validate_module()
    folds = module.walk_forward_folds()
    assert folds
    for fold in folds:
        assert date.fromisoformat(fold["test"][1]) < HOLDOUT_START
    assert folds[-1]["test_year"] == DEV_END.year


def test_walk_forward_rejects_holdout_year() -> None:
    module = _load_validate_module()
    with pytest.raises(HoldoutViolation):
        module.walk_forward_folds(last_year=HOLDOUT_START.year)
