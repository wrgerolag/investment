"""补齐退市股票的不复权日线与阶梯因子（方案 A 之后的前置数据）。

为什么需要
----------
2026-11-19 的 B 阶段回补只写了腾讯前复权行（2020-01-02 ~ 退市日），而方案 A
（2026-11-24 切读）之后所有价格都必须来自「不复权 + 阶梯因子」。
结果：368 只退市股里 214 只只有 qfq、30 只有 raw、124 只无任何日线
→ 全市场回测的早期截面会系统性缺失，构成幸存者偏差。

数据源
------
baostock query_history_k_data_plus(adjustflag=3) 对退市股仍保留全历史
（已验证 sh.600001 1998-01-22 ~ 2009-12-29 共 2,885 行；
sz.000005 1990-12-19 ~ 2024-04-26 共 8,146 行）。
因子用 query_adjust_factor（阶梯，只在除权日返回行）。

清洗
----
* 只保留 trade_date <= delist_date 的行：baostock 在退市后仍会返回
  价格不变、成交量为空的占位行（000005 退市后到 2024-04-26）。
* 丢弃 volume<=0 或 close<=0 的行。
* 因子写入 adj_factor_step / adj_factor_build，走方案 A 的同一张表。

可续跑：data/repairs/delisted_raw_progress.json 记录逐只结论，
done / no_bars / no_factor 会跳过；failed 下次重试。

用法::

    python scripts/backfill_delisted_raw.py --limit 5
    python scripts/backfill_delisted_raw.py --apply
    python scripts/backfill_delisted_raw.py --codes 000005,000023 --apply
"""

from __future__ import annotations

import argparse
import json
import socket
import sys
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pandas as pd
from loguru import logger
from sqlalchemy import text

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import load_settings  # noqa: E402
from app.data.factor import save_build, save_steps  # noqa: E402
from app.data.sources.baostock_source import BaostockSource  # noqa: E402
from app.db import get_engine, read_df, upsert_batch  # noqa: E402
from app.models import daily_bars  # noqa: E402
from app.utils.retry import NoDataError, SourceError  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
REPAIR_DIR = ROOT / "data" / "repairs"
PROGRESS_PATH = REPAIR_DIR / "delisted_raw_progress.json"
AUDIT_DIR = ROOT / "data" / "audit"

CONFLICT = ["asset_type", "code", "trade_date", "adjust"]
FINAL_STATUSES = {"done", "no_bars", "no_factor", "unsupported"}
SOURCE = "baostock:delisted"
MAX_ATTEMPTS = 3
# baostock 用裸 socket，卡死时没有任何超时（2026-11-25 曾停在 200/308 四小时）；
# 全局默认 60 秒让单只失败后进入重试而不是永久挂起。
socket.setdefaulttimeout(60)

CANDIDATES_SQL = """
SELECT d.code, d.delist_date, i.list_date
FROM instrument_delistings d
LEFT JOIN instruments i ON i.code = d.code AND i.asset_type = 'stock'
WHERE d.code NOT LIKE '2%' AND d.code NOT LIKE '9%'
  AND (
      -- 从未补过不复权行（214 只有 qfq、124 只完全无行情）
      NOT EXISTS (
          SELECT 1 FROM daily_bars b
          WHERE b.code = d.code AND b.asset_type = 'stock' AND b.adjust = 'none'
      )
      -- 补过日线但因子还没落库（上一轮 save_steps 参数 bug 留下的半成品）
      OR (
          EXISTS (
              SELECT 1 FROM daily_bars b
              WHERE b.code = d.code AND b.asset_type = 'stock' AND b.adjust = 'none'
                AND b.source = 'baostock:delisted'
          )
          AND NOT EXISTS (
              SELECT 1 FROM adj_factor_build ab
              WHERE ab.code = d.code AND ab.asset_type = 'stock'
                AND ab.note LIKE '退市股回补%'
          )
      )
  )
ORDER BY d.delist_date DESC NULLS LAST, d.code
"""


def load_progress() -> dict[str, Any]:
    if not PROGRESS_PATH.exists():
        return {}
    try:
        data = json.loads(PROGRESS_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def save_progress(progress: dict[str, Any]) -> None:
    REPAIR_DIR.mkdir(parents=True, exist_ok=True)
    PROGRESS_PATH.write_text(json.dumps(progress, ensure_ascii=False, indent=1, default=str), encoding="utf-8")


def as_date(value: Any) -> date | None:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return pd.Timestamp(value).date()
    except Exception:  # noqa: BLE001
        return None


def clean_bars(bars: list[Any], delist_date: date | None) -> list[Any]:
    """去掉退市后占位行与零成交行（纯函数）。"""
    kept: list[Any] = []
    for bar in bars:
        if bar.trade_date is None:
            continue
        if delist_date is not None and bar.trade_date > delist_date:
            continue
        if not bar.close or bar.close <= 0:
            continue
        if bar.volume is None or bar.volume <= 0:
            continue
        kept.append(bar)
    return kept


def bar_rows(bars: list[Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for bar in bars:
        row = bar.to_row()
        row["adjust"] = "none"
        row["asset_type"] = "stock"
        row["source"] = SOURCE
        rows.append(row)
    return rows


def steps_series(steps: list[tuple[date, Any]]) -> pd.Series:
    if not steps:
        return pd.Series(dtype="float64", index=pd.DatetimeIndex([]))
    data = {pd.Timestamp(day): float(factor) for day, factor in steps}
    return pd.Series(data).sort_index()


def process_code(
    source: BaostockSource,
    engine: Any,
    code: str,
    list_date: date | None,
    delist_date: date | None,
    *,
    apply: bool,
) -> dict[str, Any]:
    start = list_date or date(1990, 1, 1)
    end = min(delist_date or date.today(), date.today())
    if start > end:
        return {"status": "no_bars", "rows": 0, "note": "上市日晚于退市日"}

    bars = source.fetch_daily_bars(code, start, end, asset_type="stock", adjust="none")
    bars = clean_bars(bars, delist_date)
    if not bars:
        return {"status": "no_bars", "rows": 0, "note": f"baostock 无 {start}~{end} 日线"}

    steps = source.fetch_adjust_factors(code, "stock")
    series = steps_series(steps)

    if not apply:
        return {
            "status": "dry_run",
            "rows": len(bars),
            "factor_steps": int(len(series)),
            "first_bar": bars[0].trade_date,
            "last_bar": bars[-1].trade_date,
        }

    written = upsert_batch(daily_bars, bar_rows(bars), conflict_cols=CONFLICT, engine=engine)
    # save_steps 收的是 [(日期, 因子)] 序列；传 pd.Series 会被当成「浮点数列表」而报
    # TypeError: cannot unpack non-iterable float object（2026-11-25 首轮踩到）。
    save_steps(engine, code, "stock", steps)
    save_build(
        engine,
        code,
        "stock",
        status="done" if len(series) else "no_events",
        n_steps=int(len(series)),
        first_date=bars[0].trade_date,
        last_date=bars[-1].trade_date,
        note="退市股回补（baostock）",
    )
    return {
        "status": "done",
        "rows": len(bars),
        "written": written,
        "factor_steps": int(len(series)),
        "first_bar": bars[0].trade_date,
        "last_bar": bars[-1].trade_date,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="补齐退市股票的不复权日线与阶梯因子")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--codes", default="", help="只跑这些代码（逗号分隔）")
    parser.add_argument("--limit", type=int, default=0, help="最多处理多少只（0=全部）")
    parser.add_argument("--apply", action="store_true", help="真正写库；默认只统计")
    parser.add_argument("--retry", action="store_true", help="重试失败与历史结论")
    parser.add_argument("--log-every", type=int, default=10)
    args = parser.parse_args()

    settings = load_settings(args.config)
    engine = get_engine(settings)
    candidates = read_df(text(CANDIDATES_SQL), engine=engine)
    if args.codes:
        wanted = {c.strip().zfill(6) for c in args.codes.split(",") if c.strip()}
        candidates = candidates[candidates["code"].isin(wanted)]
    progress = {} if args.retry else load_progress()

    todo: list[dict[str, Any]] = []
    skipped = 0
    for _, row in candidates.iterrows():
        code = row["code"]
        prev = progress.get(code) or {}
        if prev.get("status") in FINAL_STATUSES:
            skipped += 1
            continue
        todo.append({"code": code, "list_date": as_date(row["list_date"]), "delist_date": as_date(row["delist_date"])})
    if args.limit:
        todo = todo[: args.limit]

    logger.info(f"候选 {len(candidates)} 只 / 跳过已完成 {skipped} / 本轮 {len(todo)} 只（apply={args.apply}）")
    if not todo:
        return 0

    source = BaostockSource()
    started = time.time()
    counts: dict[str, int] = {}
    try:
        source.login()
        for i, item in enumerate(todo, 1):
            code = item["code"]
            result: dict[str, Any] = {}
            for attempt in range(1, MAX_ATTEMPTS + 1):
                try:
                    result = process_code(
                        source, engine, code, item["list_date"], item["delist_date"], apply=args.apply
                    )
                    result["attempts"] = attempt
                    break
                except NoDataError as exc:
                    # 源明确说「没有这只标的的历史」（B 股、早期代码）：终态，不重试。
                    result = {"status": "no_bars", "error": f"NoDataError: {exc}"[:200], "attempts": attempt}
                    break
                except SourceError as exc:
                    message = str(exc)
                    if "10004011" in message:
                        result = {"status": "unsupported", "error": message[:200], "attempts": attempt}
                        break
                    result = {"status": "failed", "error": f"SourceError: {message}"[:200], "attempts": attempt}
                    logger.warning(f"{code} 第 {attempt} 次失败：{result['error'][:160]}")
                    if attempt < MAX_ATTEMPTS:
                        time.sleep(2 * attempt)
                except Exception as exc:  # noqa: BLE001 - 单只失败不中断
                    result = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"[:200], "attempts": attempt}
                    logger.warning(f"{code} 第 {attempt} 次失败：{result['error'][:160]}")
                    if attempt < MAX_ATTEMPTS:
                        time.sleep(2 * attempt)
            result["at"] = datetime.now().isoformat(timespec="seconds")
            if args.apply and result.get("status") != "failed":
                progress[code] = result
            status = result.get("status", "failed")
            counts[status] = counts.get(status, 0) + 1
            if i % max(1, args.log_every) == 0 or i == len(todo):
                elapsed = time.time() - started
                rate = i / elapsed if elapsed else 0
                logger.info(f"[{i}/{len(todo)}] {code} {status} rows={result.get('rows', 0)} steps={result.get('factor_steps', 0)} | {counts} | {rate:.2f}/s")

            if args.apply and i % 5 == 0:
                save_progress(progress)
    finally:
        source.logout()
        if args.apply:
            save_progress(progress)

    summary = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "apply": args.apply,
        "candidates": len(candidates),
        "processed": len(todo),
        "counts": counts,
        "elapsed_seconds": round(time.time() - started, 1),
    }
    AUDIT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out = AUDIT_DIR / f"backfill_delisted_raw_{stamp}.json"
    out.write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    logger.info(f"完成：{counts}，摘要 {out}")
    return 1 if counts.get("failed") else 0


if __name__ == "__main__":
    raise SystemExit(main())
