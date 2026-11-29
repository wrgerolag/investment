"""用实际日线检查数据源合约，按资产和复权口径报告，整个检查只读。"""

from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
from datetime import date
from statistics import median

from app.data.sources.akshare_source import AkshareSource
from app.data.sources.baostock_source import BaostockSource
from app.data.sources.efinance_source import EfinanceSource
from app.data.sources.xueqiu_source import XueqiuSource

SOURCES = {
    "akshare": AkshareSource, "baostock": BaostockSource,
    "efinance": EfinanceSource, "xueqiu": XueqiuSource,
}
# 每个适配器只请求其明确支持的口径。雪球只有前复权日线。
SAMPLES = {
    "akshare": (("510300", "etf", "none"), ("510300", "etf", "qfq"), ("000300", "index", "none")),
    "baostock": (("600519", "stock", "none"), ("600519", "stock", "qfq")),
    "efinance": (("600519", "stock", "none"), ("600519", "stock", "qfq")),
    "xueqiu": (("510300", "etf", "qfq"),),
}


def sample(name: str, code: str, kind: str, adjust: str, day: date) -> dict:
    source = SOURCES[name](timeout=8)
    if not source.is_available():
        raise ValueError("数据源依赖缺失")
    bars = source.fetch_daily_bars(code, day, day, asset_type=kind, adjust=adjust)
    if len(bars) != 1:
        raise ValueError("决策日缺少单条有效日线")
    bar = bars[0]
    values = [bar.open, bar.high, bar.low, bar.close]
    if (bar.code != code or bar.trade_date != day or bar.adjust != adjust
            or any(value is None or not math.isfinite(value) or value <= 0 for value in values)
            or not bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high):
        raise ValueError("代码、日期、复权标签或 OHLC 合约不符")
    if kind != "index" and (bar.volume is None or not math.isfinite(bar.volume) or bar.volume <= 0):
        raise ValueError("个股/ETF 成交量缺失或无效")
    if kind != "index" and adjust == "none":
        if bar.amount is None or not math.isfinite(bar.amount) or bar.amount <= 0:
            raise ValueError("缺少成交额，无法核对股/手单位")
        vwap = bar.amount / bar.volume
        if not 0.95 * bar.low <= vwap <= 1.05 * bar.high:
            raise ValueError("成交额 / 成交量不落在当日价格区间，疑似单位不符")
    return {"source": name, "endpoint": bar.source, "code": code, "asset_type": kind,
            "adjust": adjust, "date": str(day), "close": bar.close, "ok": True}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--day", required=True, type=date.fromisoformat, help="已收盘的交易日")
    parser.add_argument("--source", action="append", choices=SOURCES)
    parser.add_argument("--sample", metavar=("SOURCE", "CODE", "ASSET", "ADJUST"), nargs=4, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.sample:
        try:
            print(json.dumps(sample(*args.sample, args.day), ensure_ascii=False))
            return 0
        except Exception as exc:  # 数据源诊断不会返回请求 URL 或凭据。
            error = str(exc) if type(exc) is ValueError else type(exc).__name__
            print(json.dumps({"ok": False, "error": error}, ensure_ascii=False))
            return 1
    outcomes = []
    for name in args.source or SOURCES:
        for code, kind, adjust in SAMPLES[name]:
            ident = {"source": name, "code": code, "asset_type": kind, "adjust": adjust}
            try:
                child = subprocess.run(
                    [sys.executable, "-m", "scripts.check_market_sources", "--day", str(args.day),
                     "--sample", name, code, kind, adjust],
                    text=True, capture_output=True, timeout=15,
                )
                payload = json.loads(child.stdout.strip().splitlines()[-1])
            except subprocess.TimeoutExpired:
                payload = {"ok": False, "error": "timeout"}
            except (IndexError, ValueError):
                payload = {"ok": False, "error": "worker_failed"}
            outcomes.append({**ident, **payload})
    # 可比样本按同交易日、标的、复权口径对拍。
    by_contract = {}
    for row in outcomes:
        if row["ok"]:
            by_contract.setdefault((row["code"], row["adjust"]), []).append(row)
    for group in by_contract.values():
        peers = [row["close"] for row in group]
        if len(peers) > 1 and (max(peers) - min(peers)) / median(peers) > 0.01:
            for row in group:
                row.update(ok=False, error="同口径跨源收盘价差异超过 1%")
    print(json.dumps(outcomes, ensure_ascii=False, indent=2))
    return 0 if all(row["ok"] for row in outcomes) else 1


if __name__ == "__main__":
    raise SystemExit(main())
