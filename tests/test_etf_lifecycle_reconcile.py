"""universe / instruments 的 ETF 生命周期口径对齐（只测纯规划函数，不连库）。"""

from __future__ import annotations

import importlib.util
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
CHECKED_AT = datetime(2026, 11, 19, 12, 0, 0)


def _load_module():
    name = "reconcile_etf_lifecycle"
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / "reconcile_etf_lifecycle.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_missing_instrument_is_inserted_and_universe_normalized() -> None:
    module = _load_module()
    universe = [
        {"code": "158900", "name": "均衡主动ETF南方", "status": "active", "data_status": "unlisted"},
        {"code": "510300", "name": "沪深300ETF", "status": "active", "data_status": None},
    ]
    plan = module.plan_reconciliation(universe, [], checked_at=CHECKED_AT)

    assert [row["code"] for row in plan["insert"]] == ["158900"]
    inserted = plan["insert"][0]
    assert inserted["lifecycle_status"] == "unlisted"
    assert inserted["lifecycle_source"] == "universe_unlisted"
    assert inserted["status"] == "unlisted"  # 不能记 active，否则日常同步会反复抓空
    assert inserted["market"] == "SZ"
    # 未上市的 universe 行不再自称 active
    assert plan["update_universe"] == [{"code": "158900", "status": "non_normal"}]
    assert plan["update_instruments"] == []


def test_existing_active_instrument_is_corrected_not_duplicated() -> None:
    module = _load_module()
    universe = [
        {"code": "562720", "name": "电网设备ETF天弘", "status": "non_normal", "data_status": "unlisted"}
    ]
    instruments = [{"code": "562720", "lifecycle_status": "active"}]
    plan = module.plan_reconciliation(universe, instruments, checked_at=CHECKED_AT)

    assert plan["insert"] == []
    assert [row["code"] for row in plan["update_instruments"]] == ["562720"]
    assert plan["update_instruments"][0]["lifecycle_status"] == "unlisted"
    assert plan["update_universe"] == []  # 已经是 non_normal，不重复改


def test_already_aligned_is_noop() -> None:
    module = _load_module()
    universe = [
        {"code": "581030", "name": "质量主动ETF华夏", "status": "non_normal", "data_status": "unlisted"}
    ]
    instruments = [{"code": "581030", "lifecycle_status": "unlisted"}]
    plan = module.plan_reconciliation(universe, instruments, checked_at=CHECKED_AT)

    assert plan["insert"] == []
    assert plan["update_instruments"] == []
    assert plan["update_universe"] == []
    assert plan["stale_instruments"] == []


def test_stale_instrument_is_reported_only() -> None:
    module = _load_module()
    # 库里说 unlisted，但源侧已不再标记：只报告，留给行情新鲜度重新判定
    universe = [{"code": "510300", "name": "沪深300ETF", "status": "active", "data_status": None}]
    instruments = [{"code": "510300", "lifecycle_status": "unlisted"}]
    plan = module.plan_reconciliation(universe, instruments, checked_at=CHECKED_AT)

    assert plan["stale_instruments"] == ["510300"]
    assert plan["insert"] == []
    assert plan["update_instruments"] == []
