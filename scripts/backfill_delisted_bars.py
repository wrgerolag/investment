"""B 阶段：补齐已退市标的在面板区间内的历史行情（腾讯前复权）。

范围
----
`instrument_delistings` 里**没有任何 qfq 日线**的标的（2026-11-19 为 363 只）。
按需求，只补 **2020-01-02 ~ 退市日** 这一段；退市日早于 2020-01-02 的
标的窗口为空，标记 `before_panel`，不抓取（它们本来就进不了 2023+ 截面）。

数据源
------
腾讯 `stock_zh_a_hist_tx`（akshare）：支持前复权、含 B 股、退市后仍可取；
volume 单位已为股、amount 为元。逐只约 2~3 秒（按年分页），比东财稳定
（东财在当前网络被 IP 阻断），比新浪可靠（新浪接口返回空 JSON）。

失败原因严格分四类
------------------
* ``no_code``       源无此代码（返回空）
* ``short_history`` 源只保留近几年（起始晚于要求起点 365 天以上）
* ``code_reused``   代码已改号/回收（返回了退市日之后的行情）
* ``rate_limited``  本次仍被限流/异常未跑完（**不算确认缺失**，下次续跑）

只有前三类算"确认缺失"。``pending``（--limit 截断、未尝试）也归入第 4 类
的统计里，不能被当成"源没有"。

可续跑：``data/repairs/delisted_backfill_progress.json`` 记录逐只结果；
已确定的四类结论会跳过，``rate_limited`` 下次重试。

用法::

    python scripts/backfill_delisted_bars.py --apply --limit 100
    python scripts/backfill_delisted_bars.py --apply            # 跑完剩余
    python scripts/backfill_delisted_bars.py --report-only      # 只重算报告
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd
from loguru import logger
from sqlalchemy import text

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import load_settings  # noqa: E402
from app.db import get_engine, read_df, transaction  # noqa: E402
from app.models import CONFLICT_KEYS  # noqa: E402

#: daily_bars 的唯一键（单一真源）。内联 SQL 也必须跟着它走，
#: 否则改键后这条路径会以 42P10 静默失败。
BARS_CONFLICT_SQL = ", ".join(CONFLICT_KEYS["daily_bars"])

ROOT = Path(__file__).resolve().parents[1]
REPAIR_DIR = ROOT / "data" / "repairs"
PROGRESS_PATH = REPAIR_DIR / "delisted_backfill_progress.json"

PANEL_START = date(2020, 1, 2)
#: 起始晚于要求起点这么多天 → 判定「源只保留近几年」（更可能是长期停牌）
SHORT_HISTORY_DAYS = 365
#: 首根日线允许晚于要求起点、末根允许早于退市日的天数（容忍停牌/退市整理期）
START_TOLERANCE_DAYS = 30
END_TOLERANCE_DAYS = 60
#: 返回行情越过退市日这么多天 → 代码已被回收给新证券
REUSE_SLACK_DAYS = 5

FINAL_STATUSES = {"covered", "no_code", "short_history", "code_reused"}


def required_window(list_date: date | None, delist_date: date | None) -> tuple[date, date] | None:
    """面板要求补齐的区间；退市早于面板起点时返回 None。"""
    if list_date is None or pd.isna(list_date):
        list_date = None
    if delist_date is None or pd.isna(delist_date):
        delist_date = None
    if delist_date is None or delist_date < PANEL_START:
        return None
    start = PANEL_START if list_date is None else max(PANEL_START, list_date)
    if start > delist_date:
        return None
    return start, delist_date


def classify(frame: pd.DataFrame | None, start: date, end: date) -> dict[str, Any]:
    """把一次抓取结果归入四类或 covered（纯函数）。"""
    if frame is None or frame.empty:
        return {"status": "no_code", "rows": 0, "note": "源返回空"}
    work = frame.copy()
    work["date"] = pd.to_datetime(work["date"], errors="coerce")
    work["close"] = pd.to_numeric(work["close"], errors="coerce")
    work = work.dropna(subset=["date", "close"]).sort_values("date")
    if work.empty:
        return {"status": "no_code", "rows": 0, "note": "源返回空"}

    first = work["date"].iloc[0].date()
    last = work["date"].iloc[-1].date()
    if first > end or last > end + timedelta(days=REUSE_SLACK_DAYS):
        return {
            "status": "code_reused",
            "rows": len(work),
            "first_bar": first,
            "last_bar": last,
            "note": "返回行情越过退市日，代码可能已被回收给新证券",
        }
    start_gap = (first - start).days
    end_gap = (end - last).days
    if start_gap > SHORT_HISTORY_DAYS:
        return {
            "status": "short_history",
            "rows": len(work),
            "first_bar": first,
            "last_bar": last,
            "start_gap_days": start_gap,
            "note": f"首根日线晚于要求起点 {start_gap} 天（源只保留近几年，或长期停牌）",
        }
    note = ""
    if start_gap > START_TOLERANCE_DAYS or end_gap > END_TOLERANCE_DAYS:
        note = f"起始缺口 {start_gap} 天 / 末尾缺口 {end_gap} 天（可能停牌/退市整理）"
    return {
        "status": "covered",
        "rows": len(work),
        "first_bar": first,
        "last_bar": last,
        "start_gap_days": start_gap,
        "end_gap_days": end_gap,
        "note": note,
    }


def fetch_tx(code: str, exchange: str, start: date, end: date) -> pd.DataFrame:
    import akshare as ak

    symbol = f"{exchange.lower()}{code}"
    return ak.stock_zh_a_hist_tx(
        symbol=symbol,
        start_date=start.strftime("%Y%m%d"),
        end_date=end.strftime("%Y%m%d"),
        adjust="qfq",
        timeout=20,
    )


def load_progress() -> dict[str, dict[str, Any]]:
    if not PROGRESS_PATH.is_file():
        return {}
    try:
        data = json.loads(PROGRESS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_progress(progress: dict[str, dict[str, Any]]) -> None:
    PROGRESS_PATH.parent.mkdir(parents=True, exist_ok=True)
    PROGRESS_PATH.write_text(
        json.dumps(progress, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )


def write_code(
    engine,
    *,
    code: str,
    name: str | None,
    exchange: str,
    list_date: date | None,
    delist_date: date,
    frame: pd.DataFrame,
) -> int:
    """写日线 + 补 instruments 行（同日线一个事务）。"""
    work = frame.copy()
    work["date"] = pd.to_datetime(work["date"], errors="coerce")
    for column in ("open", "close", "high", "low", "volume", "amount"):
        work[column] = pd.to_numeric(work[column], errors="coerce")
    work = work.dropna(subset=["date", "close"]).sort_values("date")
    work["pct_chg"] = work["close"].pct_change() * 100.0

    rows = [
        {
            "code": code,
            "trade_date": row["date"].date(),
            "open": row.get("open"),
            "high": row.get("high"),
            "low": row.get("low"),
            "close": row.get("close"),
            "volume": row.get("volume"),
            "amount": row.get("amount"),
            "pct_chg": None if pd.isna(row.get("pct_chg")) else float(row["pct_chg"]),
            "source": "tencent_qfq",
        }
        for _, row in work.iterrows()
    ]
    with transaction(engine) as conn:
        conn.execute(
            text(
                """
                INSERT INTO instruments
                    (code, asset_type, name, market, status, lifecycle_status,
                     list_date, delist_date, lifecycle_source, lifecycle_checked_at)
                VALUES
                    (:code, 'stock', :name, :market, 'delisted', 'delisted',
                     :list_date, :delist_date, 'exchange_delist_list', now())
                ON CONFLICT (code, asset_type) DO UPDATE SET
                    lifecycle_status = 'delisted',
                    delist_date = EXCLUDED.delist_date,
                    list_date = COALESCE(instruments.list_date, EXCLUDED.list_date),
                    lifecycle_source = 'exchange_delist_list',
                    lifecycle_checked_at = now()
                """
            ),
            {
                "code": code,
                "name": name,
                "market": exchange,
                "list_date": list_date or rows[0]["trade_date"],
                "delist_date": delist_date,
            },
        )
        conn.execute(
            text(
                f"""
                INSERT INTO daily_bars
                    (code, trade_date, open, high, low, close, volume, amount,
                     pct_chg, adjust, asset_type, source)
                VALUES
                    (:code, :trade_date, :open, :high, :low, :close, :volume, :amount,
                     :pct_chg, 'qfq', 'stock', :source)
                ON CONFLICT ({BARS_CONFLICT_SQL}) DO UPDATE SET
                    open = EXCLUDED.open, high = EXCLUDED.high,
                    low = EXCLUDED.low, close = EXCLUDED.close,
                    volume = EXCLUDED.volume, amount = EXCLUDED.amount,
                    pct_chg = EXCLUDED.pct_chg, asset_type = EXCLUDED.asset_type,
                    source = EXCLUDED.source,
                    updated_at = now()
                """
            ),
            rows,
        )
    return len(rows)


def load_targets(engine, extra_codes: set[str] | None = None) -> pd.DataFrame:
    """缺口清单：当前无 qfq 日线的退市标的 + 本次已补过的代码。

    已补过的代码仍保留在清单里，否则分母会随着补数一起缩小，
    覆盖率就永远只剩「还没补的那部分」，报告失真。
    """
    return read_df(
        text(
            """
            SELECT d.code, d.name, d.exchange, d.list_date, d.delist_date
            FROM instrument_delistings d
            LEFT JOIN (SELECT DISTINCT code FROM daily_bars WHERE adjust='qfq') b
                   ON b.code = d.code
            WHERE b.code IS NULL
               OR d.code = ANY(string_to_array(:extra, ','))
            ORDER BY d.delist_date DESC NULLS LAST, d.code
            """
        ),
        {"extra": ",".join(sorted(extra_codes or set()))},
        engine=engine,
    )


def summarize(targets: pd.DataFrame, progress: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """按需求口径统计：363 / 窗口为空 / 覆盖率 / 四类原因。"""
    rows: list[dict[str, Any]] = []
    for _, row in targets.iterrows():
        code = str(row["code"])
        delist = row["delist_date"]
        delist = None if pd.isna(delist) else delist
        window = required_window(row["list_date"], delist)
        item = progress.get(code)
        if window is None:
            status = "before_panel"
            note = "退市早于面板起点 2020-01-02，要求窗口为空"
        elif item is None:
            status = "pending"
            note = "尚无抓取记录"
        else:
            status = str(item.get("status"))
            note = str(item.get("note") or "")
        rows.append(
            {
                "code": code,
                "name": row["name"],
                "exchange": row["exchange"],
                "delist_date": None if delist is None else delist.isoformat(),
                "in_window": window is not None,
                "can_affect_2023_panel": bool(delist and delist >= date(2023, 1, 1)),
                "status": status,
                "rows": 0 if item is None else int(item.get("rows") or 0),
                "first_bar": None if item is None else item.get("first_bar"),
                "last_bar": None if item is None else item.get("last_bar"),
                "note": note,
            }
        )

    frame = pd.DataFrame(rows)
    in_window = frame[frame["in_window"]]
    affected = frame[frame["can_affect_2023_panel"]]
    counts = frame["status"].value_counts().to_dict()
    rate_limited = int(counts.get("rate_limited", 0)) + int(counts.get("pending", 0))
    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "total_gap": int(len(frame)),
        "before_panel": int(counts.get("before_panel", 0)),
        "in_window": int(len(in_window)),
        "covered": int(counts.get("covered", 0)),
        "no_code": int(counts.get("no_code", 0)),
        "short_history": int(counts.get("short_history", 0)),
        "code_reused": int(counts.get("code_reused", 0)),
        "rate_limited": rate_limited,
        "pending": int(counts.get("pending", 0)),
        "coverage_in_window": round(len(in_window[in_window["status"] == "covered"]) / len(in_window), 4)
        if len(in_window)
        else 0.0,
        "can_affect_2023_panel": int(len(affected)),
        "covered_can_affect": int((affected["status"] == "covered").sum()),
        "coverage_can_affect": round(
            float((affected["status"] == "covered").mean()) if len(affected) else 0.0, 4
        ),
        "rows": rows,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="补齐退市标的历史行情（腾讯前复权）")
    parser.add_argument("--apply", action="store_true", help="真正抓取并落库；默认只打印计划")
    parser.add_argument("--limit", type=int, default=None, help="本次最多处理多少只")
    parser.add_argument("--sleep", type=float, default=0.3, help="每只之间的间隔秒数")
    parser.add_argument("--report-only", action="store_true", help="只按进度文件重算报告")
    args = parser.parse_args()

    settings = load_settings()
    engine = get_engine(settings)
    progress = load_progress()
    targets = load_targets(engine, set(progress))

    todo = []
    for _, row in targets.iterrows():
        code = str(row["code"])
        delist = None if pd.isna(row["delist_date"]) else row["delist_date"]
        if required_window(row["list_date"], delist) is None:
            continue
        item = progress.get(code)
        if item and str(item.get("status")) in FINAL_STATUSES:
            continue
        todo.append(row)

    print(f"缺口总数 {len(targets)}；窗口内待办 {len(todo)}；进度文件 {PROGRESS_PATH}")
    if args.limit is not None:
        todo = todo[: args.limit]
        print(f"--limit 生效，本次处理 {len(todo)} 只")

    if args.apply and not args.report_only:
        for index, row in enumerate(todo, start=1):
            code = str(row["code"])
            exchange = str(row["exchange"] or ("SH" if code.startswith("6") else "SZ"))
            delist = None if pd.isna(row["delist_date"]) else row["delist_date"]
            list_date = None if pd.isna(row["list_date"]) else row["list_date"]
            window = required_window(list_date, delist)
            assert window is not None
            start, end = window
            try:
                frame = fetch_tx(code, exchange, start, end)
                verdict = classify(frame, start, end)
                # 部分历史（short_history）也是有效数据，能取多少写多少；
                # code_reused 的行属于"新证券"，绝不能写进这只退市标的。
                if verdict["status"] in {"covered", "short_history"}:
                    verdict["rows"] = write_code(
                        engine,
                        code=code,
                        name=None if pd.isna(row["name"]) else row["name"],
                        exchange=exchange,
                        list_date=list_date,
                        delist_date=delist,
                        frame=frame,
                    )
                verdict["fetched_at"] = datetime.now().isoformat(timespec="seconds")
                progress[code] = verdict
                logger.info(
                    f"[{index}/{len(todo)}] {code} {verdict['status']} rows={verdict['rows']}"
                )
            except Exception as exc:  # noqa: BLE001 - 网络/限流异常统一归第四类
                progress[code] = {
                    "status": "rate_limited",
                    "rows": 0,
                    "error": f"{type(exc).__name__}: {exc}",
                    "fetched_at": datetime.now().isoformat(timespec="seconds"),
                }
                logger.warning(f"[{index}/{len(todo)}] {code} rate_limited: {type(exc).__name__}")
            save_progress(progress)
            time.sleep(max(0.0, args.sleep))

    report = summarize(targets, progress)
    REPAIR_DIR.mkdir(parents=True, exist_ok=True)
    out = REPAIR_DIR / f"delisted_backfill_{datetime.now():%Y%m%d}.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(
        f"\n缺口 {report['total_gap']}：窗口为空 {report['before_panel']}，"
        f"窗口内 {report['in_window']}，covered {report['covered']}，"
        f"no_code {report['no_code']}，short_history {report['short_history']}，"
        f"code_reused {report['code_reused']}，rate_limited/pending {report['rate_limited']}"
    )
    print(
        f"覆盖率（窗口内）= {report['coverage_in_window']:.1%}；"
        f"可影响 2023+ 面板 {report['can_affect_2023_panel']} 只，覆盖 {report['covered_can_affect']} "
        f"({report['coverage_can_affect']:.1%})"
    )
    print(f"已写出 {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
