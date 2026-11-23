"""对齐 `universe` 与 `instruments` 的 ETF 生命周期口径。

问题（2026-11-19 核对）
-----------------------
* `universe` 有 1,715 只 ETF，其中 21 只 `data_status='unlisted'`
  （雪球有代码无行情：新批未上市 / 已终止），但它们**从未注册进
  `instruments`**；
* `instruments` 只有 1,694 只 ETF，且 `lifecycle_status` 全是 `active`；
* `universe.status` 对那 21 只仍是 `active` —— 同一套池子，两处说法相反。

以哪边为准
----------
上市状态以 **`universe.data_status='unlisted'`** 为准：它是源侧探测事实
（`data_status_reason` + `data_status_at` 可复核），不是本地推断。
`instruments.lifecycle_status` 是唯一的生命周期字段，据此补齐：

* 缺行 → 插入 `instruments`（`lifecycle_status='unlisted'`，
  `lifecycle_source='universe_unlisted'`）；
* `status` 记 `unlisted` 而不是 `active`：日常同步只挑 `status='active'`，
  避免每天对"无证券"的代码反复抓空；
* `universe.status` 从 `active` 改为 `non_normal`，消除同一行自相矛盾。

反向漂移（库里说 unlisted、源侧已不再标记）只报告、不自动改：是否恢复
active 要由行情新鲜度（`backfill_instrument_lifecycle.py`）重新判定。

用法::

    python scripts/reconcile_etf_lifecycle.py            # dry-run，只打印计划
    python scripts/reconcile_etf_lifecycle.py --apply    # 落库 + 写 repair 报告

幂等：重复执行不会重复插入，也不会重复改状态。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import text

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import load_settings  # noqa: E402
from app.db import get_engine, read_df, transaction  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
REPAIR_DIR = ROOT / "data" / "repairs"


def infer_market(code: str) -> str:
    """按代码段推断交易所：5 开头为沪市，其余 ETF 归深市。"""
    return "SH" if str(code).startswith("5") else "SZ"


def plan_reconciliation(
    universe_rows: list[dict[str, Any]],
    instrument_rows: list[dict[str, Any]],
    *,
    checked_at: datetime,
) -> dict[str, Any]:
    """纯函数：算出要对两张表做的写入（不碰数据库，便于测试）。

    Args:
        universe_rows: ETF 行，需含 code/name/status/data_status。
        instrument_rows: 现有 ETF 行，需含 code/lifecycle_status。

    Returns:
        ``insert`` / ``update_instruments`` / ``update_universe`` /
        ``stale_instruments`` 四个清单。
    """
    unlisted = [
        row for row in universe_rows if str(row.get("data_status") or "") == "unlisted"
    ]
    unlisted_codes = {str(row["code"]) for row in unlisted}
    existing = {str(row["code"]): row for row in instrument_rows}

    insert: list[dict[str, Any]] = []
    update_instruments: list[dict[str, Any]] = []
    update_universe: list[dict[str, Any]] = []

    for row in unlisted:
        code = str(row["code"])
        if code not in existing:
            insert.append(
                {
                    "code": code,
                    "asset_type": "etf",
                    "name": row.get("name"),
                    "market": infer_market(code),
                    "status": "unlisted",
                    "lifecycle_status": "unlisted",
                    "lifecycle_source": "universe_unlisted",
                    "lifecycle_checked_at": checked_at,
                }
            )
        elif str(existing[code].get("lifecycle_status") or "") != "unlisted":
            update_instruments.append(
                {
                    "code": code,
                    "lifecycle_status": "unlisted",
                    "lifecycle_source": "universe_unlisted",
                    "lifecycle_checked_at": checked_at,
                }
            )
        if str(row.get("status") or "") != "non_normal":
            update_universe.append({"code": code, "status": "non_normal"})

    stale = sorted(
        str(row["code"])
        for row in instrument_rows
        if str(row.get("lifecycle_status") or "") == "unlisted"
        and str(row["code"]) not in unlisted_codes
    )
    return {
        "insert": insert,
        "update_instruments": update_instruments,
        "update_universe": update_universe,
        "stale_instruments": stale,
    }


def apply_plan(engine, plan: dict[str, Any]) -> None:
    with transaction(engine) as conn:
        if plan["insert"]:
            conn.execute(
                text(
                    """
                    INSERT INTO instruments
                        (code, asset_type, name, market, status, lifecycle_status,
                         lifecycle_source, lifecycle_checked_at)
                    VALUES
                        (:code, :asset_type, :name, :market, :status, :lifecycle_status,
                         :lifecycle_source, :lifecycle_checked_at)
                    ON CONFLICT (code, asset_type) DO NOTHING
                    """
                ),
                plan["insert"],
            )
        if plan["update_instruments"]:
            conn.execute(
                text(
                    """
                    UPDATE instruments SET
                        lifecycle_status = :lifecycle_status,
                        lifecycle_source = :lifecycle_source,
                        lifecycle_checked_at = :lifecycle_checked_at
                    WHERE code = :code AND asset_type = 'etf'
                    """
                ),
                plan["update_instruments"],
            )
        if plan["update_universe"]:
            conn.execute(
                text(
                    """
                    UPDATE universe SET status = :status
                    WHERE code = :code AND asset_type = 'etf'
                      AND status <> :status
                    """
                ),
                plan["update_universe"],
            )


def main() -> int:
    parser = argparse.ArgumentParser(description="对齐 universe / instruments 的 ETF 生命周期口径")
    parser.add_argument("--apply", action="store_true", help="真正落库；默认 dry-run")
    args = parser.parse_args()

    settings = load_settings()
    engine = get_engine(settings)

    universe_rows = read_df(
        text(
            """SELECT code, name, status, data_status FROM universe
               WHERE asset_type = 'etf'"""
        ),
        engine=engine,
    ).to_dict("records")
    instrument_rows = read_df(
        text(
            """SELECT code, lifecycle_status FROM instruments
               WHERE asset_type = 'etf'"""
        ),
        engine=engine,
    ).to_dict("records")

    checked_at = datetime.now()
    plan = plan_reconciliation(
        universe_rows, instrument_rows, checked_at=checked_at
    )

    print(f"universe ETF {len(universe_rows)} 只；instruments ETF {len(instrument_rows)} 只")
    print(
        f"计划：插入 {len(plan['insert'])}，改 lifecycle {len(plan['update_instruments'])}，"
        f"改 universe.status {len(plan['update_universe'])}，"
        f"反向漂移 {len(plan['stale_instruments'])}"
    )
    for row in plan["insert"]:
        print(f"  + {row['code']} {row['name']} -> unlisted（补齐 instruments 行）")
    for code in plan["stale_instruments"]:
        print(f"  ! {code} 库里是 unlisted，但源侧已不再标记（只报告，不自动改）")

    if not args.apply:
        print("\ndry-run：未写库。确认后加 --apply。")
        return 0

    apply_plan(engine, plan)
    report = {
        "generated_at": checked_at.isoformat(timespec="seconds"),
        "universe_etf": len(universe_rows),
        "instruments_etf_before": len(instrument_rows),
        "inserted": plan["insert"],
        "updated_instruments": plan["update_instruments"],
        "updated_universe": plan["update_universe"],
        "stale_instruments": plan["stale_instruments"],
        "rule": (
            "以 universe.data_status='unlisted'（源侧事实）为准；"
            "instruments 补齐 unlisted 行，universe.status 改 non_normal"
        ),
    }
    REPAIR_DIR.mkdir(parents=True, exist_ok=True)
    out = REPAIR_DIR / f"etf_lifecycle_reconcile_{checked_at:%Y%m%d}.json"
    out.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    print(f"\n已落库并写出 {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
