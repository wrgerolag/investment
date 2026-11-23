"""feedback_report 的未来区间取价必须按 asset_type 分流。

同一代码可能既是股票又是基金（000411/000960/000016）：基金用 `fund_nav`，
股票/ETF 用对应 `asset_type` 的日线。这里只测纯分支函数，不连库。
"""

from __future__ import annotations

import importlib.util
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"


def _load_module():
    name = "feedback_report"
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / "feedback_report.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


class _Conn:
    def __init__(self, rows):
        self.rows = rows
        self.calls: list[tuple[str, dict]] = []

    def execute(self, stmt, params=None):
        self.calls.append((str(stmt), dict(params or {})))
        return _Result(self.rows)


def test_fund_reads_fund_nav_not_daily_bars():
    module = _load_module()
    conn = _Conn([(2.50,), (2.60,), (2.45,)])
    high, low, source = module._future_range(
        conn, lambda s: s, code="000411", asset_type="fund",
        day=date(2026, 10, 21), n=5,
    )
    sql, params = conn.calls[0]
    assert "FROM fund_nav" in sql
    assert "daily_bars" not in sql
    assert params == {"code": "000411", "day": date(2026, 10, 21), "n": 5}
    assert (high, low, source) == (2.60, 2.45, "fund_nav")


def test_stock_reads_daily_bars_with_asset_type_filter():
    module = _load_module()
    conn = _Conn([(9.8, 9.1), (10.2, 9.6)])
    high, low, source = module._future_range(
        conn, lambda s: s, code="000960", asset_type="stock",
        day=date(2026, 10, 21), n=5,
    )
    sql, params = conn.calls[0]
    assert "FROM daily_bars" in sql
    assert "asset_type = :asset_type" in sql
    assert params["asset_type"] == "stock"
    assert (high, low, source) == (10.2, 9.1, "daily_bars")
