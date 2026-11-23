"""退市行情补齐：窗口计算与四类原因判定（纯函数，不联网）。"""

from __future__ import annotations

import importlib.util
import sys
from datetime import date
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"


def _load_module():
    name = "backfill_delisted_bars"
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / "backfill_delisted_bars.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _frame(dates: list[str]) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "date": dates,
            "open": [1.0] * len(dates),
            "close": [1.0] * len(dates),
            "high": [1.0] * len(dates),
            "low": [1.0] * len(dates),
            "volume": [100.0] * len(dates),
            "amount": [100.0] * len(dates),
        }
    )


def test_required_window_skips_pre_panel_delisting() -> None:
    module = _load_module()
    assert module.required_window(date(1997, 1, 1), date(2019, 12, 13)) is None
    assert module.required_window(None, None) is None
    assert module.required_window(date(2024, 6, 1), date(2026, 7, 1)) == (
        date(2024, 6, 1),
        date(2026, 7, 1),
    )
    assert module.required_window(date(1997, 1, 1), date(2022, 7, 4)) == (
        date(2020, 1, 2),
        date(2022, 7, 4),
    )


def test_classify_empty_is_no_code() -> None:
    module = _load_module()
    verdict = module.classify(_frame([]), date(2020, 1, 2), date(2023, 6, 30))
    assert verdict["status"] == "no_code"


def test_classify_full_range_is_covered() -> None:
    module = _load_module()
    frame = _frame(["2020-01-02", "2021-06-01", "2023-06-30"])
    verdict = module.classify(frame, date(2020, 1, 2), date(2023, 6, 30))
    assert verdict["status"] == "covered"
    assert verdict["first_bar"] == date(2020, 1, 2)
    assert verdict["last_bar"] == date(2023, 6, 30)


def test_classify_late_start_is_short_history() -> None:
    module = _load_module()
    frame = _frame(["2022-01-04", "2022-06-01"])
    verdict = module.classify(frame, date(2020, 1, 2), date(2023, 6, 30))
    assert verdict["status"] == "short_history"


def test_classify_bars_after_delist_is_code_reused() -> None:
    module = _load_module()
    frame = _frame(["2020-01-02", "2020-06-01", "2024-05-01"])
    verdict = module.classify(frame, date(2020, 1, 2), date(2021, 6, 30))
    assert verdict["status"] == "code_reused"
