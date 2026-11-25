"""可写设置：白名单、范围校验与覆盖层读写（app/settings_store.py）。"""

from __future__ import annotations

import json

import pytest

from app.config import AppSettings
from app.settings_store import (
    SettingsOverrideError,
    apply_overrides,
    clear_overrides,
    load_overrides,
    save_overrides,
    snapshot,
)


def _settings() -> AppSettings:
    return AppSettings()


def test_snapshot_is_whitelist_only():
    data = snapshot(_settings())
    keys = {field["key"] for field in data["fields"]}
    # 预算资金必须可编辑（用户明确要求），凭据类字段永远不进白名单。
    assert "budget.total_capital" in keys
    assert "database.dsn" not in keys
    assert "web.port" not in keys
    assert data["values"]["budget.total_capital"] == 100000.0
    assert data["groups"][0] == "预算与资金"
    for field in data["fields"]:
        assert {"key", "label", "group", "kind", "step", "help"} <= set(field)


def test_save_and_reload_overrides(tmp_path):
    path = tmp_path / "overrides.json"
    nested = save_overrides(
        {"budget.total_capital": 250000, "etf_plan.stop_atr_multiple": 2.2}, path=path
    )
    assert nested == {
        "budget": {"total_capital": 250000.0},
        "etf_plan": {"stop_atr_multiple": 2.2},
    }
    assert json.loads(path.read_text(encoding="utf-8")) == nested

    applied = apply_overrides(_settings(), load_overrides(path=path))
    assert applied.budget.total_capital == 250000.0
    assert applied.etf_plan.stop_atr_multiple == 2.2
    # 未覆盖的字段保持默认值
    assert applied.budget.etf_plan_equity == 0.0


def test_invalid_value_rejected(tmp_path):
    path = tmp_path / "overrides.json"
    with pytest.raises(SettingsOverrideError):
        save_overrides({"budget.total_capital": -1}, path=path)
    assert not path.exists()


def test_unknown_key_ignored(tmp_path):
    path = tmp_path / "overrides.json"
    path.write_text(
        json.dumps({"budget": {"total_capital": 180000}, "nope": {"field": 1}}),
        encoding="utf-8",
    )
    assert load_overrides(path=path) == {"budget": {"total_capital": 180000.0}}


def test_clear_overrides_by_key(tmp_path):
    path = tmp_path / "overrides.json"
    save_overrides(
        {"budget.total_capital": 300000, "etf_plan.participation": 0.02}, path=path
    )
    remaining = clear_overrides(["budget.total_capital"], path=path)
    assert remaining == {"etf_plan": {"participation": 0.02}}
    applied = apply_overrides(_settings(), load_overrides(path=path))
    assert applied.budget.total_capital == 100000.0
    assert applied.etf_plan.participation == 0.02


def test_clear_all_removes_file(tmp_path):
    path = tmp_path / "overrides.json"
    save_overrides({"budget.total_capital": 300000}, path=path)
    assert clear_overrides(keys=None, path=path) == {}
    assert not path.exists()
