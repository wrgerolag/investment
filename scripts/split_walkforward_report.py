"""把既有 walk-forward 结果按「开发段 2023–2024 / holdout 2025–2026」拆开重报。

只读 ``data/walk_forward.json``，写新的 ``data/walk_forward_split_20261119.json``，
不覆盖旧文件。

为什么必须拆
------------
旧 WF 的 12 折里有 6 折落在 2025–2026，而 2025 起已被冻结为 holdout。
把两段混在一起算"样本外"，会把已经消费过的 holdout 当成新证据。
"""

from __future__ import annotations

import json
import math
import statistics
from datetime import date
from pathlib import Path
from statistics import NormalDist

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "data" / "walk_forward.json"
OUT = ROOT / "data" / "walk_forward_split_20261119.json"


def segment(daily: list[float], folds: list[dict]) -> tuple[list[list[float]], float]:
    """按 fold 顺序切分拼接的逐日收益；用报告的总收益校准每段长度。"""
    out: list[list[float]] = []
    pos = 0
    err = 0.0
    for fold in folds:
        target = float(fold["total_return"])
        days = int(fold["days"])
        best: tuple[float, int] | None = None
        for length in range(max(1, days - 3), min(days + 3, len(daily) - pos) + 1):
            seg = daily[pos : pos + length]
            equity = math.prod(1.0 + x for x in seg)
            candidate = abs((equity - 1.0) - target)
            if best is None or candidate < best[0]:
                best = (candidate, length)
        assert best is not None
        err += best[0]
        out.append(daily[pos : pos + best[1]])
        pos += best[1]
    return out, round(err, 6)


def metrics(rets: list[float]) -> dict:
    if not rets:
        return {"days": 0}
    total = math.prod(1.0 + x for x in rets) - 1.0
    days = len(rets)
    mean = statistics.fmean(rets)
    sd = statistics.stdev(rets) if days > 1 else 0.0
    se = sd / math.sqrt(days) if days > 0 else 0.0
    t = mean / se if se > 0 else None
    p = None if t is None else 1.0 - NormalDist().cdf(t)
    equity = peak = 1.0
    mdd = 0.0
    for r in rets:
        equity *= 1.0 + r
        peak = max(peak, equity)
        mdd = min(mdd, equity / peak - 1.0)
    return {
        "days": days,
        "total_return": round(total, 4),
        "annual_return": round((1.0 + total) ** (252.0 / days) - 1.0, 4),
        "t_stat": None if t is None else round(t, 3),
        "p_value_one_sided": None if p is None else round(p, 4),
        "max_drawdown": round(mdd, 4),
        "win_rate": round(sum(1 for x in rets if x > 0) / days, 4),
        "annual_vol": round(sd * math.sqrt(252), 4),
    }


def main() -> int:
    payload = json.loads(SOURCE.read_text(encoding="utf-8"))
    folds = payload["folds"]
    segs, err = segment(payload["daily_returns"], folds)

    windows = {
        "dev_2023_2024": [i for i, f in enumerate(folds) if int(f["test_year"]) <= 2024],
        "holdout_2025_2026": [i for i, f in enumerate(folds) if int(f["test_year"]) >= 2025],
    }
    result: dict = {
        "generated_at": date.today().isoformat(),
        "source": str(SOURCE.relative_to(ROOT)),
        "generated_by": "python scripts/split_walkforward_report.py",
        "note": (
            "2025-01-01 起属于已消费 holdout，不能当作独立样本外；"
            "dev 段也只用于复核，不再作为晋级证据。"
        ),
        "segment_error": err,
        "reported_verdict": {
            "t_stat": payload.get("t_stat"),
            "p_value": payload.get("p_value"),
            "significant_at_5pct": payload.get("significant_at_5pct"),
        },
        "windows": {},
        "per_account": {},
        "folds": [
            {
                "account": f["account"],
                "test_year": f["test_year"],
                "reported_total_return": f["total_return"],
                "reconstructed_total_return": round(math.prod(1 + x for x in segs[i]) - 1, 4),
                "params": f.get("params"),
            }
            for i, f in enumerate(folds)
        ],
    }

    for name, indexes in windows.items():
        rets: list[float] = []
        for i in indexes:
            rets.extend(segs[i])
        result["windows"][name] = {
            "years": sorted({int(folds[i]["test_year"]) for i in indexes}),
            **metrics(rets),
        }

    for account in sorted({f["account"] for f in folds}):
        account_idx = {name: [i for i in indexes if folds[i]["account"] == account] for name, indexes in windows.items()}
        result["per_account"][account] = {}
        for name, indexes in account_idx.items():
            rets = [x for i in indexes for x in segs[i]]
            result["per_account"][account][name] = metrics(rets)

    OUT.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    print("=" * 88)
    print("walk-forward 拆口径（annual / t / total / maxDD）")
    print("=" * 88)
    header = f"{'账户':16s} {'区间':20s} {'天数':>5s} {'年化':>9s} {'t值':>8s} {'总收益':>9s} {'回撤':>9s}"
    print(header)
    print("-" * len(header))
    for account, buckets in result["per_account"].items():
        for name in ("dev_2023_2024", "holdout_2025_2026"):
            m = buckets[name]
            if not m.get("days"):
                continue
            print(
                f"{account[:16]:16s} {name:20s} {m['days']:>5d} "
                f"{m['annual_return'] * 100:>8.2f}% {m['t_stat']:>8.3f} "
                f"{m['total_return'] * 100:>8.2f}% {m['max_drawdown'] * 100:>8.2f}%"
            )
    print("-" * len(header))
    for name, m in result["windows"].items():
        print(
            f"{'【合计】':16s} {name:20s} {m['days']:>5d} "
            f"{m['annual_return'] * 100:>8.2f}% {m['t_stat']:>8.3f} "
            f"{m['total_return'] * 100:>8.2f}% {m['max_drawdown'] * 100:>8.2f}%"
        )
    print(f"\n分段校准误差：{err}")
    print(f"已导出：{OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
