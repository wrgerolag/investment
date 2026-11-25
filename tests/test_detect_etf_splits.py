"""ETF 份额折算检测的判定逻辑测试（`scripts/detect_etf_splits.py`）。

不打网络、不写库：只测 classify 的分支与边界。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "detect_etf_splits.py"
_spec = importlib.util.spec_from_file_location("detect_etf_splits", _SCRIPT)
assert _spec and _spec.loader
detect = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(detect)


class TestClassify:
    def test_structural_drop_is_split_even_with_odd_ratio(self) -> None:
        """-32.5% 只可能是折算；比例 1:3.073 这种非整数照样要认。"""
        status, implied = detect.classify(0.325364)
        assert status == "confirmed"
        assert implied == pytest.approx(1 / 0.325364)

    def test_single_day_bad_point_rejected(self) -> None:
        """跌 50% 次日又涨回 2 倍：是坏点，不是折算。"""
        status, _ = detect.classify(0.5, next_ratio=2.05)
        assert status == "data_error_rebound"

    def test_market_crash_inside_limit_not_split(self) -> None:
        """2025-04-07 那种 -15% 是双创 ETF 的 20% 跌停内行情，不能当折算。"""
        status, implied = detect.classify(0.845, next_ratio=1.02)
        assert status == "not_split_ratio"
        assert implied is None

    def test_up_jump_is_data_error(self) -> None:
        assert detect.classify(10.0)[0] == "data_error"
