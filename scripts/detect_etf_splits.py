"""检测 ETF 份额折算并补记合成复权阶梯（设计见 docs/design/data-gap-fill-and-daily-refresh.md §2.3）。

份额折算（拆分/合并）会让不复权价单日跳变，而 baostock 的复权因子表不含这类事件
（例如 159220 在 2025-11-10 由 1.240 折为 0.627，因子表无记录）。本脚本从日线自己
找候选：单日 |涨跌幅| 超过阈值、隐含折算比例接近常见整数比、成交量同步放大。

判定通过后写一条合成阶梯：f_new = f_prev / ratio（ratio = 当日收盘 / 前收盘），
这样 qfq = raw * f / f_last 在折算日连续，指数层面的"假跌"消失。

用法：
    python scripts/detect_etf_splits.py                 # 只报告（写 data/reports）
    python scripts/detect_etf_splits.py --apply         # 写库（adj_factor_step, src=etf-split）
    python scripts/detect_etf_splits.py --codes 159220 --apply
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pandas as pd
from sqlalchemy import Engine, text

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import load_settings  # noqa: E402
from app.data import factor as factor_mod  # noqa: E402
from app.db import get_engine, read_df  # noqa: E402

# 单日跌幅阈值：ETF 日涨跌停 10%，超过 12% 的下跌只可能是份额折算或数据错误。
DROP_THRESHOLD = -0.12
# 单日跌破 -21% 视为结构性折算：ETF 日价格限制最宽 20%（双创类），
# 单日跌破 -21% 不可能是行情，只剩份额折算或坏点两种解释（坏点由次日回弹排除）。
STRUCTURAL_DROP = 0.79
# 次日价格回弹超过 25% 视为坏点（折算不会次日再涨回去）。
REBOUND_LIMIT = 1.25

SQL = """
SELECT code, trade_date, prev_close, close, volume, prev_volume, next_close
FROM (
    SELECT code,
           trade_date,
           close,
           lag(close) OVER (PARTITION BY code ORDER BY trade_date) AS prev_close,
           volume,
           lag(volume) OVER (PARTITION BY code ORDER BY trade_date) AS prev_volume,
           lead(close) OVER (PARTITION BY code ORDER BY trade_date) AS next_close
    FROM daily_bars
    WHERE asset_type = 'etf' AND adjust = 'none' AND trade_date >= :since
) t
WHERE prev_close IS NOT NULL AND prev_close > 0 AND close > 0
  AND close / prev_close - 1 <= :drop
ORDER BY code, trade_date
"""

FIRST_BAR_SQL = """
SELECT code, MIN(trade_date) AS first_date
FROM daily_bars
WHERE asset_type = 'etf' AND adjust = 'none'
GROUP BY code
"""


def classify(ratio: float, next_ratio: float | None = None) -> tuple[str, float | None]:
    """返回 (状态, 隐含折算比例)。

    状态：confirmed（份额折算）/ data_error（上涨跳变）/ data_error_rebound（坏点）/ not_split_ratio（行情）。
    折算比例不必是整数——很多 ETF 的折算比例就是任意小数（如 1:3.073），
    因此只按「跌幅超过涨跌停上限」这一结构性事实判定，不再猜整数比。
    """
    if ratio >= 1.0:
        return "data_error", None
    if next_ratio is not None and next_ratio > REBOUND_LIMIT:
        return "data_error_rebound", None  # 单日坏点，次日已修回
    if ratio <= STRUCTURAL_DROP:
        return "confirmed", 1.0 / ratio
    return "not_split_ratio", None


def find_candidates(engine: Engine, *, since: date, codes: list[str] | None = None) -> list[dict[str, Any]]:
    frame = read_df(text(SQL), {"since": since, "drop": DROP_THRESHOLD}, engine=engine)
    if frame.empty:
        return []
    first = read_df(text(FIRST_BAR_SQL), engine=engine)
    first_map = dict(zip(first["code"], first["first_date"], strict=False))
    wanted = set(codes) if codes else None
    rows: list[dict[str, Any]] = []
    for raw in frame.itertuples(index=False):
        code = str(raw.code)
        if wanted is not None and code not in wanted:
            continue
        trade_day = raw.trade_date
        if isinstance(trade_day, datetime):
            trade_day = trade_day.date()
        first_day = first_map.get(code)
        if isinstance(first_day, datetime):
            first_day = first_day.date()
        if first_day == trade_day:
            continue  # 上市首日无前收，不参与
        prev_close = float(raw.prev_close)
        close = float(raw.close)
        ratio = close / prev_close
        prev_volume = float(raw.prev_volume) if raw.prev_volume is not None else None
        volume_ratio = (float(raw.volume) / prev_volume) if prev_volume and prev_volume > 0 else None
        next_ratio = None
        if raw.next_close is not None and close > 0:
            next_ratio = float(raw.next_close) / close
        status, implied = classify(ratio, next_ratio)
        day_ts = pd.Timestamp(trade_day)
        steps = factor_mod.load_steps(engine, code, "etf")
        existing = None
        if steps is not None and not steps.empty:
            near = steps[steps.index == day_ts]
            existing = float(near.iloc[0]) if len(near) else None
        prev_factor = 1.0
        if steps is not None and not steps.empty:
            before = steps[steps.index < day_ts]
            if len(before):
                prev_factor = float(before.iloc[-1])
        rows.append(
            {
                "code": code,
                "trade_date": trade_day,
                "prev_close": round(prev_close, 4),
                "close": round(close, 4),
                "ratio": round(ratio, 6),
                "implied_ratio": implied,
                "volume_ratio": None if volume_ratio is None else round(volume_ratio, 3),
                "existing_step": existing,
                "prev_factor": round(prev_factor, 6),
                "new_factor": round(prev_factor / ratio, 6),
                "status": "has_step" if existing is not None else status,
            }
        )
    return rows


def apply_rows(engine: Engine, rows: list[dict[str, Any]]) -> int:
    by_code: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        if row["status"] != "confirmed":
            continue
        by_code.setdefault(row["code"], []).append(row)
    written = 0
    for code, items in by_code.items():
        steps = factor_mod.load_steps(engine, code, "etf")
        first_bar = read_df(
            text("SELECT MIN(trade_date) AS d FROM daily_bars WHERE asset_type='etf' AND adjust='none' AND code=:code"),
            {"code": code},
            engine=engine,
        )
        first_day = first_bar["d"].iloc[0]
        if isinstance(first_day, datetime):
            first_day = first_day.date()
        # 保证折算之前存在一条阶梯，否则 factor_for 会用首条阶梯值兜底整个前段。
        if steps is None or steps.empty:
            factor_mod.save_steps(engine, code, "etf", [(first_day, 1.0)])
            steps = factor_mod.load_steps(engine, code, "etf")
        for row in items:
            day_ts = pd.Timestamp(row["trade_date"])
            current = factor_mod.load_steps(engine, code, "etf")
            needs_base = current is None or current.empty or not len(current[current.index < day_ts])
            if needs_base and first_day < row["trade_date"]:
                # 折算之前没有阶梯时，前段会退化成「首条阶梯值兜底」，
                # 等于整段按折算后因子缩放——必须在首个交易日落一条 1.0 起点。
                factor_mod.upsert_step(engine, code, "etf", first_day, 1.0, src="etf-split")
                current = factor_mod.load_steps(engine, code, "etf")
            before = current[current.index < day_ts] if current is not None and not current.empty else None
            prev_factor = float(before.iloc[-1]) if before is not None and len(before) else 1.0
            factor_mod.upsert_step(engine, code, "etf", row["trade_date"], prev_factor / row["ratio"], src="etf-split")
            written += 1
        fresh = factor_mod.load_steps(engine, code, "etf")
        factor_mod.save_build(
            engine,
            code,
            "etf",
            status="done",
            n_steps=0 if fresh is None else len(fresh),
            first_date=None if fresh is None else fresh.index[0].date(),
            last_date=None if fresh is None else fresh.index[-1].date(),
            note="ETF 份额折算补记：" + ",".join(str(row["trade_date"]) for row in items),
        )
    return written


def write_report(rows: list[dict[str, Any]]) -> Path:
    out_dir = Path("data/reports")
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = out_dir / f"etf_split_candidates_{stamp}.csv"
    fieldnames = list(rows[0].keys()) if rows else ["code"]
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    return path


def main() -> int:
    parser = argparse.ArgumentParser(description="检测 ETF 份额折算并补记合成阶梯")
    parser.add_argument("--config", "-c", default="config.yaml")
    parser.add_argument("--since", default="2005-01-01")
    parser.add_argument("--codes", default="", help="逗号分隔，只处理这些代码")
    parser.add_argument("--apply", action="store_true", help="写入 adj_factor_step")
    args = parser.parse_args()
    settings = load_settings(args.config)
    engine = get_engine(settings)
    since = date.fromisoformat(args.since)
    codes = [item.strip() for item in args.codes.split(",") if item.strip()]
    rows = find_candidates(engine, since=since, codes=codes or None)
    counts: dict[str, int] = {}
    for row in rows:
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    path = write_report(rows)
    summary = {"candidates": len(rows), "by_status": counts, "report": str(path), "applied": 0}
    if args.apply:
        summary["applied"] = apply_rows(engine, rows)
    print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))
    confirmed = [row for row in rows if row["status"] == "confirmed"]
    for row in confirmed[:20]:
        print(f"{row['code']} {row['trade_date']} ratio={row['ratio']:.4f} k={row['implied_ratio']} vol={row['volume_ratio']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
