"""回填 / 刷新标的全生命周期状态（退市 / 清盘 / 未上市 / 未知）。

核心逻辑在 :mod:`app.data.lifecycle`，本脚本是手工刷新入口：

    python scripts/backfill_instrument_lifecycle.py            # 抓交易所名录 + 全量重算
    python scripts/backfill_instrument_lifecycle.py --offline  # 只用手头名录，不联网

日更不需要跑本脚本：`afc data-fill`（`fill_day`）内置了 7 天到期的自动刷新。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import load_settings  # noqa: E402
from app.data.lifecycle import listing_gap, refresh_lifecycle  # noqa: E402
from app.db import get_engine  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--offline", action="store_true", help="不联网，只用库内退市名录")
    args = parser.parse_args()

    settings = load_settings()
    engine = get_engine(settings)
    summary = refresh_lifecycle(engine, offline=args.offline, force=True)
    print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))

    gap = listing_gap(engine)
    print(f"\n退市名录 {gap['total']} 只；其中有本地日线 {gap['with_bars']} 只，缺 {gap['missing']} 只")
    print("（缺行情的部分是幸存者偏差的真实缺口，用 scripts/backfill_delisted_raw.py 补）")
    return 1 if summary.get("errors") else 0


if __name__ == "__main__":
    raise SystemExit(main())
