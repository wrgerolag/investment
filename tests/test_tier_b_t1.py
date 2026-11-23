"""Tier B：场外基金按 T+1 净值成交，基准也延迟一天建仓。"""

from __future__ import annotations

import importlib.util
import sys
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"


def _load_module():
    name = "validate_tier_b"
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / "validate_tier_b.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_buy_hold_enters_on_t_plus_1_nav() -> None:
    module = _load_module()
    days = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]
    code = module.FUND_UNIVERSE[0]
    frames = {code: pd.DataFrame({"trade_date": days, "close": [1.0, 2.0, 3.0]})}

    total, _drawdown, daily = module._buy_hold(frames, days, entry_lag_days=1)
    # T+1（1/3 净值 2.0）建仓：1/4 涨到 3.0 → +50%，而不是从 1.0 起算的 +200%
    assert total == pytest.approx(0.5)
    assert len(daily) == 1


def test_buy_hold_default_is_t_plus_1() -> None:
    module = _load_module()
    days = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]
    code = module.FUND_UNIVERSE[0]
    frames = {code: pd.DataFrame({"trade_date": days, "close": [1.0, 2.0, 3.0]})}
    total, _drawdown, _daily = module._buy_hold(frames, days)
    assert total == pytest.approx(0.5)


def test_buy_hold_lag_zero_keeps_old_baseline() -> None:
    """对照：仅当显式 lag=0 时才按首日净值建仓（不再作为默认）。"""
    module = _load_module()
    days = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]
    code = module.FUND_UNIVERSE[0]
    frames = {code: pd.DataFrame({"trade_date": days, "close": [1.0, 2.0, 3.0]})}
    total, _drawdown, _daily = module._buy_hold(frames, days, entry_lag_days=0)
    assert total == pytest.approx(2.0)
