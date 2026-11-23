"""按代码取基金最新净值（用于把持仓快照折算成份额/成本）。

用法:
    python scripts/fetch_nav.py 009267 018846 008163 011609 000411 110020
"""

from __future__ import annotations

import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import load_settings  # noqa: E402
from app.data.sources import build_registry  # noqa: E402


def main() -> int:
    codes = sys.argv[1:]
    if not codes:
        print("用法: python scripts/fetch_nav.py <代码> [代码...]")
        return 1

    settings = load_settings()
    registry = build_registry(
        settings.data_sources.priority,
        adjust=settings.strategy.adjust,
        timeout=settings.data_sources.timeout_seconds,
    )
    print(f"数据源优先级：{[s.name for s in registry.sources]}")
    print(f"{'code':8s} {'source':10s} {'nav_date':12s} {'unit_nav':>10s} {'acc_nav':>10s} {'daily%':>8s}")
    print("-" * 62)

    end = date.today()
    start = end - timedelta(days=20)
    for code in codes:
        result = registry.fetch_fund_nav(code, start, end)
        if not result.navs:
            reasons = "; ".join(f"{a.source}:{a.error[:40]}" for a in result.attempts)
            print(f"{code:8s} 取数失败 -> {reasons}")
            continue
        latest = result.navs[-1]
        print(
            f"{code:8s} {result.source:10s} {str(latest.nav_date):12s} "
            f"{latest.unit_nav if latest.unit_nav is not None else float('nan'):10.4f} "
            f"{latest.acc_nav if latest.acc_nav is not None else float('nan'):10.4f} "
            f"{latest.daily_return if latest.daily_return is not None else float('nan'):8.2f}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
