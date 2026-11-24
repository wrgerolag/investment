"""重建后复权阶梯因子（方案 A，2026-11-24）。

背景
----
037 数据包的「后复权因子」是逐日序列（后复权价/不复权价），实测逐日波动，
按 qfq = raw × f / f(last) 现算会把因子噪声注入所有指标（docs/design/
data-package-import.md §7.2）。方案 A 改用 baostock `query_adjust_factor` 的
除权除息日阶梯因子：hfq = raw × backAdjustFactor，qfq(t) = raw(t)×f(t)/f(last)。

用法::

    python scripts/rebuild_adjust_factors.py                 # 断点续跑全部
    python scripts/rebuild_adjust_factors.py --limit 20      # 小批验证
    python scripts/rebuild_adjust_factors.py --codes 000001,510300 --force
    python scripts/rebuild_adjust_factors.py --retry-errors  # 只重跑 error
    python scripts/rebuild_adjust_factors.py --dry-run --limit 5

写入 adj_factor_step（阶梯行）与 adj_factor_build（台账）。每个代码一个事务：
先删该代码旧阶梯行再插入；失败整体回滚，可无限重跑。GLOBAL_LIMITER 已限速
2 次/秒，7,600 只代码约 1 小时。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from sqlalchemy import text  # noqa: E402

from app.config import load_settings  # noqa: E402
from app.data.factor import (  # noqa: E402
    UNSUPPORTED_ERROR_CODES,
    factor_decreases,
    fetch_adjust_steps,
    load_build,
    logout_source,
    save_build,
    save_steps,
)
from app.db import get_engine  # noqa: E402
from app.utils.retry import NoDataError, SourceError  # noqa: E402

PAIRS_SQL = """
SELECT code, asset_type FROM (
    SELECT code, asset_type FROM instruments WHERE asset_type IN ('stock', 'etf')
    UNION
    SELECT DISTINCT code, asset_type FROM daily_bars
    WHERE asset_type IN ('stock', 'etf') AND adjust = 'qfq'
) pairs
ORDER BY asset_type, code
"""

#: 默认已终态、无需重跑的状态
FINAL_STATUSES = frozenset({"done", "no_events", "unsupported"})


def _load_pairs(engine, codes: list[str] | None, limit: int | None, asset_types: set[str] | None):
    with engine.connect() as conn:
        rows = conn.exec_driver_sql(PAIRS_SQL).all()
    pairs = [(str(row[0]), str(row[1])) for row in rows]
    if asset_types:
        pairs = [pair for pair in pairs if pair[1] in asset_types]
    if codes:
        wanted = {code.strip() for code in codes if code.strip()}
        pairs = [pair for pair in pairs if pair[0] in wanted]
    if limit:
        pairs = pairs[:limit]
    return pairs


def _note_for(steps, kept: int | None = None) -> str | None:
    parts: list[str] = []
    drops = factor_decreases(steps)
    if drops:
        shown = ",".join(day.isoformat() for day in drops[:8])
        more = "" if len(drops) <= 8 else f",+{len(drops) - 8}"
        parts.append(f"decreases={len(drops)}:{shown}{more}")
    if kept:
        parts.append(f"kept_existing={kept}")
    return "; ".join(parts) or None


def _process(engine, source, code: str, asset_type: str, *, start: date, end: date, dry_run: bool):
    attempts = 0
    last_error: Exception | None = None
    while attempts < 3:
        attempts += 1
        try:
            steps = fetch_adjust_steps(code, asset_type, start=start, end=end)
            break
        except NoDataError as exc:
            steps = []
            last_error = exc
            break
        except SourceError as exc:
            message = str(exc)
            if any(err in message for err in UNSUPPORTED_ERROR_CODES):
                if not dry_run:
                    save_build(engine, code, asset_type, status="unsupported", note=message[:400])
                return "unsupported", 0
            last_error = exc
            if attempts < 3:
                time.sleep(2.0 * attempts)
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            if attempts < 3:
                time.sleep(2.0 * attempts)
    else:
        steps = None

    if steps is None:
        if not dry_run:
            note = f"{type(last_error).__name__}: {last_error}"[:400] if last_error else None
            save_build(engine, code, asset_type, status="error", note=note)
        return "error", 0

    steps = sorted(steps, key=lambda item: item[0])
    if not steps:
        existing = 0
        if not dry_run:
            # 空结果 = 无公司行动（因子恒 1.0）。不删既有阶梯行：宁可保留上次的
            # 好数据，也不因为一次空响应把因子清掉。
            with engine.connect() as conn:
                existing = int(
                    conn.execute(
                        text(
                            "SELECT count(*) FROM adj_factor_step "
                            "WHERE code = :code AND asset_type = :asset_type"
                        ),
                        {"code": code, "asset_type": asset_type},
                    ).scalar()
                    or 0
                )
            save_build(
                engine,
                code,
                asset_type,
                status="no_events",
                n_steps=existing,
                note=_note_for([], kept=existing),
            )
        return "no_events", existing

    if not dry_run:
        count = save_steps(engine, code, asset_type, steps)
        save_build(
            engine,
            code,
            asset_type,
            status="done",
            n_steps=count,
            first_date=steps[0][0],
            last_date=steps[-1][0],
            note=_note_for(steps),
        )
    return "done", len(steps)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="重建后复权阶梯因子（baostock）")
    parser.add_argument("--codes", help="逗号分隔的代码白名单")
    parser.add_argument("--asset-types", default="stock,etf", help="逗号分隔，默认 stock,etf")
    parser.add_argument("--limit", type=int, default=None, help="只处理前 N 只（按 asset_type, code 排序）")
    parser.add_argument("--start", default="1990-01-01", help="因子起始日（默认 1990-01-01）")
    parser.add_argument("--end", default=None, help="因子截止日（默认今天）")
    parser.add_argument("--force", action="store_true", help="忽略台账，全部重跑")
    parser.add_argument("--retry-errors", action="store_true", help="只重跑 status=error 的代码")
    parser.add_argument("--dry-run", action="store_true", help="不写库，只打印")
    parser.add_argument("--log-every", type=int, default=50, help="每 N 只打印一次进度")
    args = parser.parse_args(argv)

    settings = load_settings("config.yaml")
    engine = get_engine(settings, for_long_task=True)
    asset_types = {item.strip() for item in args.asset_types.split(",") if item.strip()}
    codes = [item for item in (args.codes or "").split(",")] if args.codes else None

    pairs = _load_pairs(engine, codes, args.limit, asset_types)
    build = load_build(engine)
    todo: list[tuple[str, str]] = []
    for code, asset_type in pairs:
        row = build.get((code, asset_type))
        status = (row or {}).get("status")
        if not args.force:
            if args.retry_errors:
                if status != "error":
                    continue
            elif status in FINAL_STATUSES:
                continue
        todo.append((code, asset_type))

    start = date.fromisoformat(args.start)
    end = date.fromisoformat(args.end) if args.end else date.today()
    print(
        f"待处理 {len(todo)} / 共 {len(pairs)} 只（asset_types={sorted(asset_types)}，"
        f"start={start} end={end}，dry_run={args.dry_run}）",
        flush=True,
    )

    from app.data.factor import _source  # noqa: PLC0415

    source = _source()
    started = time.perf_counter()
    counts: dict[str, int] = {}
    steps_total = 0
    failed: list[dict[str, Any]] = []
    try:
        for index, (code, asset_type) in enumerate(todo, start=1):
            status, n_steps = _process(
                engine, source, code, asset_type, start=start, end=end, dry_run=args.dry_run
            )
            counts[status] = counts.get(status, 0) + 1
            steps_total += n_steps
            if status == "error":
                failed.append({"code": code, "asset_type": asset_type})
            if index % args.log_every == 0 or index == len(todo):
                elapsed = time.perf_counter() - started
                rate = index / elapsed if elapsed > 0 else 0.0
                remaining = (len(todo) - index) / rate if rate > 0 else 0.0
                print(
                    f"[{index}/{len(todo)}] {code}.{asset_type} {status} steps={n_steps} | "
                    f"{dict(sorted(counts.items()))} | {rate:.2f}/s ETA {remaining / 60:.0f}min",
                    flush=True,
                )
    except KeyboardInterrupt:
        print("中断：已完成的部分已逐代码提交，可直接重跑续传", flush=True)
    finally:
        logout_source()

    elapsed = time.perf_counter() - started
    summary = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "requested": len(todo),
        "processed": sum(counts.values()),
        "counts": counts,
        "steps_written": steps_total,
        "elapsed_seconds": round(elapsed, 1),
        "failed": failed[:200],
        "dry_run": args.dry_run,
    }
    # 全量重建已经把事件抓到 end，日更水位直接推到 end，下次只补新增事件。
    if not args.dry_run:
        try:
            from app.data.factor import save_sync_day

            save_sync_day(engine, end)
        except Exception as exc:  # noqa: BLE001 - 水位写失败不影响重建结果
            print(f"注意：日更水位写入失败（{exc}），下次日更会重扫最近 7 天", flush=True)

    out_dir = ROOT / "data" / "audit"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"rebuild_adjust_factors_{datetime.now():%Y%m%d-%H%M%S}.json"
    out_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"完成：{summary['counts']}，写入 {steps_total} 行阶梯，用时 {elapsed / 60:.1f} 分钟", flush=True)
    print(f"摘要：{out_path}", flush=True)
    if failed:
        print(f"失败 {len(failed)} 只（可 --retry-errors 重跑）", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
