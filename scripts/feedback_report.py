"""F10-4：反馈 → 参数**人工确认建议**通道（只产出建议，绝不自动改 config）。

做什么
------
读取 ``actual`` 真实成交轨（``trades`` 关联 ``trade_plan``），按
**ATR 止损倍数 / 入场方式**分组，输出「若把止损倍数从 1.5 调到 2.0，
历史止损后 5 日涨回率从 X% 降到 Y%」这类对照，写入
``data/feedback_suggestions.json``，供用户在配置里确认后再生效。

边界（不可违反）
--------------
* **只产出建议，不自动改 config**：脚本不打开任何配置文件写入，
  产物里 ``config_written=false`` / ``applied=false`` 显式标注。
  自动按历史结果改参数就是自动过拟合，设计明确禁止。
* 诚实标注：样本不足（< ``--min-samples``）的组标注「样本不足，未计入结论」；
  迁移 018 的列缺失、``actual`` 轨为空、无 DB 连接时优雅降级，
  产出结构完整的空结果并标注原因（未知 fail-closed）。

用法::
    python scripts/feedback_report.py --out data/feedback_suggestions.json
    python scripts/feedback_report.py --dry-run --out data/feedback_suggestions.json
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
# 以 `python scripts/xxx.py` 直接运行时补上项目根，保证延迟导入 app.* 可用。
sys.path.insert(0, str(ROOT))

#: 当前 / 候选止损 ATR 倍数（对照的两端）
BASELINE_ATR_MULTIPLE = 1.5
CANDIDATE_ATR_MULTIPLE = 2.0
#: 止损后观察窗口（交易日）
DEFAULT_LOOKBACK_DAYS = 5
#: 每组计入结论的最小样本数（沿用诚实标注三件套）
DEFAULT_MIN_SAMPLES = 10
#: 默认产物
DEFAULT_OUT = "data/feedback_suggestions.json"
#: 迁移 018 引入的列（用于给出可读的降级原因）
REQUIRED_TRADE_COLS = ("plan_id", "suggested_price", "slippage_pct", "exec_source")
REQUIRED_PLAN_COLS = ("outcome_source", "actual_fill_price")


def _atr_bucket(multiple: float | None) -> str:
    """把 ATR 止损倍数归入 1.5x / 2.0x / 其它三档。"""
    if multiple is None:
        return "其它"
    if 1.3 <= multiple < 1.7:
        return "1.5x"
    if 1.8 <= multiple < 2.2:
        return "2.0x"
    return "其它"


def _fmt_pct(value: float | None) -> str:
    return "—" if value is None else f"{value * 100:.1f}%"


def build_suggestions(
    records: list[dict],
    lookback_days: int,
    min_samples: int,
) -> dict:
    """从止损成交流水构造分组对照与建议文本（纯函数，不碰 DB / config，可测）。

    每条 record 需含：``entry_style`` / ``atr_multiple`` / ``stop_price`` /
    ``entry_limit`` / ``future_high`` / ``future_low``。未来行情为 None 的记录
    不计入统计（显式标注条数）。
    """
    grouped: dict[tuple[str, str], list[dict]] = {}
    insufficient_future = 0
    for record in records:
        high = record.get("future_high")
        low = record.get("future_low")
        if high is None or low is None:
            insufficient_future += 1
            continue
        key = (str(record.get("entry_style") or "未标注"), _atr_bucket(record.get("atr_multiple")))
        grouped.setdefault(key, []).append(record)

    groups: list[dict] = []
    suggestions: list[str] = []
    total_usable = 0
    for (entry_style, bucket), rows in sorted(grouped.items()):
        n = len(rows)
        total_usable += n
        rebounded = 0
        still_stopped: list[dict] = []
        rebound_in_wide = 0
        for row in rows:
            entry_limit = float(row.get("entry_limit") or 0.0)
            stop_price = float(row.get("stop_price") or 0.0)
            multiple = float(row.get("atr_multiple") or 0.0)
            atr = (entry_limit - stop_price) / multiple if multiple > 0 else 0.0
            new_stop = entry_limit - CANDIDATE_ATR_MULTIPLE * atr
            high = float(row["future_high"])
            low = float(row["future_low"])
            hit = high >= entry_limit  # 止损后 5 日内涨回入场价
            if hit:
                rebounded += 1
            if atr > 0 and low <= new_stop:  # 放宽到 2.0x 仍会被止损
                still_stopped.append(row)
                if hit:
                    rebound_in_wide += 1

        current_rate = rebounded / n if n else None
        wide_rate = rebound_in_wide / len(still_stopped) if still_stopped else None
        sufficient = n >= min_samples
        groups.append(
            {
                "entry_style": entry_style,
                "atr_bucket": bucket,
                "samples": n,
                "baseline_atr_multiple": BASELINE_ATR_MULTIPLE,
                "candidate_atr_multiple": CANDIDATE_ATR_MULTIPLE,
                "rebound_rate_current": None if current_rate is None else round(current_rate, 4),
                "rebound_rate_candidate": None if wide_rate is None else round(wide_rate, 4),
                "still_stopped_at_candidate": len(still_stopped),
                "sufficient": sufficient,
                "note": "" if sufficient else "样本不足，未计入结论",
            }
        )
        if sufficient:
            suggestions.append(
                f"{entry_style}/{bucket}：若把止损倍数从 {BASELINE_ATR_MULTIPLE} 调到 "
                f"{CANDIDATE_ATR_MULTIPLE}，历史止损后 {lookback_days} 日涨回率从 "
                f"{_fmt_pct(current_rate)} 降到 {_fmt_pct(wide_rate)}"
                f"（样本 {n} 笔，放宽后仍被止损 {len(still_stopped)} 笔）；"
                "**仅为人工确认建议，不会自动改 config**。"
            )
        else:
            suggestions.append(
                f"{entry_style}/{bucket}：样本不足（{n} 笔 < {min_samples}），未计入结论。"
            )

    if not groups:
        suggestions.append(
            "样本不足，未计入结论：未读取到任何可用于对照的真实止损成交"
            "（可能迁移 018 未应用、actual 轨为空或未来行情不足）。"
        )

    notes: list[str] = []
    if insufficient_future:
        notes.append(f"{insufficient_future} 条止损单因未来 {lookback_days} 日行情不足未计入（不补空）")
    if total_usable < min_samples:
        notes.append("样本不足，未计入结论（总可用样本 < min_samples）")
    notes.append("涨回判定：止损后观察窗内最高价 >= 入场价（近似口径，未计费用）")
    notes.append("只产出人工确认建议，不自动写入 config，避免自动过拟合")

    return {
        "groups": groups,
        "suggestions": suggestions,
        "total_samples": total_usable,
        "sample_sufficient": total_usable >= min_samples,
        "config_written": False,
        "applied": False,
        "notes": notes,
    }


def _column_names(conn: Any, table: str) -> set[str]:
    """取表列名（PG information_schema；失败时抛异常由上层降级）。"""
    from sqlalchemy import text

    rows = conn.execute(
        text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = :t"
        ),
        {"t": table},
    ).fetchall()
    return {str(r[0]) for r in rows}


def _future_range(
    conn: Any, text: Any, *, code: str, asset_type: str, day: Any, n: int
) -> tuple[float | None, float | None, str]:
    """未来 n 个交易日的价格区间（high/low）。

    必须按**计划自身的资产类型**取价：同一代码可能既是股票又是基金
    （000411/000960/000016），只按 code 查 `daily_bars` 会拿股票价当基金净值。
    * fund   -> `fund_nav.unit_nav`（净值没有 high/low，用区间内最大/最小净值）；
    * 其它   -> 对应 `asset_type` 的日线 high/low。
    """
    if (asset_type or "").lower() == "fund":
        rows = conn.execute(
            text(
                """
                SELECT unit_nav FROM fund_nav
                WHERE code = :code AND nav_date > :day AND unit_nav IS NOT NULL
                ORDER BY nav_date LIMIT :n
                """
            ),
            {"code": code, "day": day, "n": n},
        ).fetchall()
        values = [float(r[0]) for r in rows if r[0] is not None]
        return (
            max(values) if values else None,
            min(values) if values else None,
            "fund_nav",
        )
    rows = conn.execute(
        text(
            """
            SELECT high, low FROM daily_bars
            WHERE code = :code AND asset_type = :asset_type AND trade_date > :day
            ORDER BY trade_date LIMIT :n
            """
        ),
        {"code": code, "asset_type": asset_type or "stock", "day": day, "n": n},
    ).fetchall()
    high = max((float(r[0]) for r in rows if r[0] is not None), default=None)
    low = min((float(r[1]) for r in rows if r[1] is not None), default=None)
    return high, low, "daily_bars"


def _load_stop_records(conn: Any, lookback_days: int) -> list[dict]:
    """读 actual 轨止损成交，并补未来 N 日 high/low。

    依赖迁移 018 的新列；缺列或查询失败由 ``main`` 捕获并降级。
    """
    from sqlalchemy import text

    missing_trade = sorted(set(REQUIRED_TRADE_COLS) - _column_names(conn, "trades"))
    missing_plan = sorted(set(REQUIRED_PLAN_COLS) - _column_names(conn, "trade_plan"))
    if missing_trade or missing_plan:
        raise RuntimeError(
            f"迁移 018 的列尚未就绪：trades 缺 {missing_trade}，trade_plan 缺 {missing_plan}"
        )

    rows = conn.execute(
        text(
            """
            SELECT t.code, t.trade_date, t.side, t.plan_id, t.suggested_price,
                   t.slippage_pct, t.exec_source,
                   tp.outcome_source, tp.actual_fill_price, tp.outcome,
                   tp.stop_price, tp.entry_limit, tp.atr, tp.entry_style, tp.holding_mode,
                   tp.asset_type
            FROM trades t
            JOIN trade_plan tp ON tp.id = t.plan_id
            WHERE t.plan_id IS NOT NULL
              AND (tp.outcome_source = 'actual' OR tp.outcome_source IS NULL)
              AND (tp.outcome ILIKE '%stop%' OR tp.outcome ILIKE '%止损%'
                   OR tp.realized_pct < 0)
            ORDER BY t.trade_date
            """
        )
    ).fetchall()

    records: list[dict] = []
    for row in rows:
        code, trade_date = row[0], row[1]
        entry_limit = float(row[11]) if row[11] is not None else None
        stop_price = float(row[10]) if row[10] is not None else None
        atr = float(row[12]) if row[12] is not None else None
        multiple = None
        if entry_limit is not None and stop_price is not None and atr and atr > 0:
            multiple = (entry_limit - stop_price) / atr
        future_high, future_low, price_source = _future_range(
            conn,
            text,
            code=str(code),
            asset_type=str(row[15] or "stock"),
            day=trade_date,
            n=lookback_days,
        )
        records.append(
            {
                "code": str(code),
                "asset_type": str(row[15] or "stock"),
                "price_source": price_source,
                "trade_date": str(trade_date),
                "entry_style": str(row[13] or "未标注"),
                "atr_multiple": multiple,
                "stop_price": stop_price,
                "entry_limit": entry_limit,
                "future_high": future_high,
                "future_low": future_low,
            }
        )
    return records


def _empty_result(reason: str, lookback_days: int, min_samples: int) -> dict:
    """无 DB / 无数据 / 列缺失时的结构完整空结果（未知 fail-closed）。"""
    base = build_suggestions([], lookback_days, min_samples)
    base["notes"] = [
        "样本不足，未计入结论",
        reason,
        *base["notes"],
    ]
    return {
        "generated_at": date.today().isoformat(),
        "source": "actual 真实成交轨（trades 关联 trade_plan）",
        "lookback_days": lookback_days,
        "min_samples": min_samples,
        "baseline_atr_multiple": BASELINE_ATR_MULTIPLE,
        "candidate_atr_multiple": CANDIDATE_ATR_MULTIPLE,
        **base,
        "raw_records": 0,
        "degraded": True,
        "degraded_reason": reason,
        "config_files_touched": [],
        "disclaimer": "本产物仅为人工确认建议，不自动改配置；历史回测不代表未来收益。",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="F10-4 反馈→参数人工确认建议（只建议，不改 config）")
    parser.add_argument(
        "--out", default=DEFAULT_OUT, help="建议 JSON 输出路径（默认 data/feedback_suggestions.json）"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="不连数据库，直接产出结构完整的空结果（离线/测试用）"
    )
    parser.add_argument(
        "--lookback-days", type=int, default=DEFAULT_LOOKBACK_DAYS,
        help="止损后观察窗口（交易日，默认 5）",
    )
    parser.add_argument(
        "--min-samples", type=int, default=DEFAULT_MIN_SAMPLES,
        help="每组计入结论的最小样本数（默认 10，少于此标注「样本不足」）",
    )
    args = parser.parse_args()

    if args.dry_run:
        payload = _empty_result("dry-run：未连接数据库，样本不足，未计入结论", args.lookback_days, args.min_samples)
    else:
        try:
            from app.config import load_settings
            from app.db import get_engine

            settings = load_settings()
            engine = get_engine(settings)
            with engine.connect() as conn:
                records = _load_stop_records(conn, args.lookback_days)
            result = build_suggestions(records, args.lookback_days, args.min_samples)
            payload = {
                "generated_at": date.today().isoformat(),
                "source": "actual 真实成交轨（trades 关联 trade_plan）",
                "lookback_days": args.lookback_days,
                "min_samples": args.min_samples,
                "baseline_atr_multiple": BASELINE_ATR_MULTIPLE,
                "candidate_atr_multiple": CANDIDATE_ATR_MULTIPLE,
                **result,
                "raw_records": len(records),
                "degraded": False,
                "degraded_reason": None,
                "config_files_touched": [],
                "disclaimer": "本产物仅为人工确认建议，不自动改配置；历史回测不代表未来收益。",
            }
        except Exception as exc:  # noqa: BLE001 - 无 DB / 列缺失 / 查询失败均优雅降级
            payload = _empty_result(
                f"读取真实成交轨失败（{type(exc).__name__}）：{str(exc)[:200]}",
                args.lookback_days,
                args.min_samples,
            )

    out = Path(args.out)
    if not out.is_absolute():
        out = ROOT / out
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    print("=" * 88)
    print("反馈 → 参数人工确认建议（F10-4）")
    print("=" * 88)
    print(f"  可用样本：{payload['total_samples']}   样本充足：{payload['sample_sufficient']}")
    print(f"  自动写配置：{payload['config_written']}   已应用：{payload['applied']}")
    if payload.get("degraded"):
        print(f"  降级原因：{payload.get('degraded_reason')}")
    for line in payload["suggestions"]:
        print(f"  · {line}")
    print(f"\n已导出：{out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
