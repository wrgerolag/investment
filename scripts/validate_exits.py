"""出场规则 A/B 回放（可复现）：单笔止损纪律到底有没有用。

对照设计
--------
两个臂共用同一套入场（双均线 20/60 + 趋势过滤 + 2 天确认，T+1 收盘成交），
差异只在出场：

* 基线 A（death_cross_only）：只按死叉离场；
* 处理 B（with_stops）：死叉离场 + `config.yaml execution` 的单笔纪律
  （初始止损 max(1.5×ATR, 2%)、止盈阶梯 +3/+6ATR 各 1/3、一档后保本位移、
  3×ATR 吊灯追踪）。

逐**标的**配对（B−A 复利总收益差）做单侧 t 检验（H₁：止损臂更高）。
标的池 = 库内全部有 qfq 日线的股票/ETF（含已退市的部分回填数据）——
幸存者偏差对两臂同时作用，配对差值对其一阶稳健，但结论仍需注明。

已知近似（诚实披露，见 `app/analysis/exit_replay.py` 模块文档）：
ATR 取入场日固定值；净值曲线为逐笔实现收益的复利阶梯；场外基金无 OHLC 不参与。

用法::

    python scripts/validate_exits.py --out data/exit_ab_validation.json
    python scripts/validate_exits.py --max-codes 300   # 快速试跑

输出带 `generated_at`，是结论的唯一出处。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import text  # noqa: E402

from app.analysis.exit_replay import (  # noqa: E402
    ExitPolicy,
    make_cost_fn,
    paired_diff,
    run_policy,
    summarize,
)
from app.analysis.trials import record_trial  # noqa: E402
from app.config import load_settings  # noqa: E402
from app.db import get_engine  # noqa: E402

START_DEFAULT = "2020-01-02"
BATCH = 400


def _codes_with_history(eng, *, start: str, min_bars: int) -> list[str]:
    stmt = text(
        """
        SELECT code FROM daily_bars
        WHERE adjust = 'qfq' AND asset_type IN ('stock','etf') AND trade_date >= :start
        GROUP BY code HAVING COUNT(*) >= :min_bars
        ORDER BY code
        """
    )
    with eng.connect() as conn:
        return [str(r[0]) for r in conn.execute(stmt, {"start": start, "min_bars": min_bars})]


def _load_batch(eng, codes: list[str], *, start: str) -> pd.DataFrame:
    codes_sql = ",".join(f"'{c}'" for c in codes)
    stmt = text(
        f"""
        SELECT code, trade_date, open, high, low, close
        FROM daily_bars
        WHERE adjust = 'qfq' AND asset_type IN ('stock','etf')
          AND trade_date >= :start AND code IN ({codes_sql})
        ORDER BY code, trade_date
        """
    )
    with eng.connect() as conn:
        frame = pd.read_sql(stmt, conn, params={"start": start})
    frame["trade_date"] = pd.to_datetime(frame["trade_date"])
    for col in ("open", "high", "low", "close"):
        frame[col] = pd.to_numeric(frame[col], errors="coerce")
    return frame.dropna(subset=["close", "open", "high", "low"])


def main() -> None:
    parser = argparse.ArgumentParser(description="出场规则 A/B：止损纪律 vs 纯死叉")
    parser.add_argument("--out", default="data/exit_ab_validation.json")
    parser.add_argument("--start", default=START_DEFAULT)
    parser.add_argument("--min-bars", type=int, default=600, help="单标的最少 qfq 日线数")
    parser.add_argument("--max-codes", type=int, default=0, help="只跑前 N 个标的（0=全部，试跑用）")
    parser.add_argument(
        "--record", action="store_true", help="把结论登记进 research trials（evaluation 类）"
    )
    args = parser.parse_args()

    settings = load_settings()
    eng = get_engine(settings)
    trading = settings.trading
    policy_base = ExitPolicy(use_stops=False)
    policy_stops = ExitPolicy(
        use_stops=True,
        stop_atr=1.5,
        min_stop_pct=0.02,
        tp_ladder=((3.0, 0.33), (6.0, 0.33)),
        trailing_atr=3.0,
        breakeven_after_tier1=True,
    )

    codes = _codes_with_history(eng, start=args.start, min_bars=args.min_bars)
    if args.max_codes:
        codes = codes[: args.max_codes]
    print(f"标的池：{len(codes)} 只（>= {args.min_bars} 根 qfq 日线，{args.start} 起）")

    returns_a: list[float] = []
    returns_b: list[float] = []
    summary_a_acc: list[dict[str, Any]] = []
    summary_b_acc: list[dict[str, Any]] = []
    n_trades_a = n_trades_b = 0
    started = time.monotonic()

    for batch_start in range(0, len(codes), BATCH):
        batch = codes[batch_start : batch_start + BATCH]
        frame = _load_batch(eng, batch, start=args.start)
        for code, group in frame.groupby("code"):
            group = group.reset_index(drop=True)
            if len(group) < args.min_bars:
                continue
            cost_a = make_cost_fn(
                asset_type="stock",
                commission_rate=trading.stock_commission_rate,
                min_commission=trading.stock_min_commission,
                stamp_tax_rate=trading.stamp_tax_rate,
                transfer_fee_rate=trading.transfer_fee_rate,
                slippage_rate=trading.slippage_rate,
            )
            cost_b = make_cost_fn(
                asset_type="stock",
                commission_rate=trading.stock_commission_rate,
                min_commission=trading.stock_min_commission,
                stamp_tax_rate=trading.stamp_tax_rate,
                transfer_fee_rate=trading.transfer_fee_rate,
                slippage_rate=trading.slippage_rate,
            )
            trades_a, total_a = run_policy(str(code), group, policy_base, cost_a)
            trades_b, total_b = run_policy(str(code), group, policy_stops, cost_b)
            if not trades_a and not trades_b:
                continue
            returns_a.append(total_a)
            returns_b.append(total_b)
            summary_a_acc.append(summarize(trades_a, total_return=total_a))
            summary_b_acc.append(summarize(trades_b, total_return=total_b))
            n_trades_a += len(trades_a)
            n_trades_b += len(trades_b)
        print(
            f"  进度 {min(batch_start + BATCH, len(codes))}/{len(codes)}，"
            f"耗时 {time.monotonic() - started:.0f}s"
        )

    def _mean(key: str, acc: list[dict[str, Any]]) -> float | None:
        values = [s[key] for s in acc if s.get(key) is not None]
        return float(sum(values) / len(values)) if values else None

    diff = paired_diff(returns_a, returns_b)
    p = diff.get("p_one_sided")
    mean = diff.get("mean_diff")
    if p is None or mean is None:
        verdict = "样本不足，无法判定"
    elif mean > 0 and p < 0.05:
        verdict = "止损纪律在本样本显著提高复利总收益（p<0.05，单侧）"
    elif mean < 0 and p < 0.05:
        verdict = "止损纪律在本样本显著降低复利总收益（p<0.05，单侧）——过早止损砍掉了之后的反弹"
    else:
        verdict = "无统计显著差异：止损纪律的收益贡献不能与噪声区分（不能当作已验证有效）"

    payload = {
        "generated_at": date.today().isoformat(),
        "window": [args.start, str(date.today())],
        "universe": {
            "n_codes": len(returns_a),
            "min_bars": args.min_bars,
            "note": "库内全部有 qfq 日线的股票/ETF（含部分回填的退市股）；幸存者偏差对两臂同时作用",
        },
        "policies": {
            "baseline": "death_cross_only（双均线死叉，无单笔止损）",
            "treatment": "with_stops（死叉 + max(1.5ATR,2%) 止损 + 3/6ATR 各 1/3 止盈 + 保本位移 + 3ATR 吊灯）",
            "shared_entry": "双均线 20/60 金叉 + 趋势过滤 + 2 天确认，T+1 收盘成交",
        },
        "baseline": {
            "mean_total_return": _mean("total_return", summary_a_acc),
            "median_total_return": _mean("median_trade_return", summary_a_acc),
            "mean_win_rate": _mean("win_rate", summary_a_acc),
            "mean_profit_factor": _mean("profit_factor", summary_a_acc),
            "n_trades": n_trades_a,
        },
        "with_stops": {
            "mean_total_return": _mean("total_return", summary_b_acc),
            "median_total_return": _mean("median_trade_return", summary_b_acc),
            "mean_win_rate": _mean("win_rate", summary_b_acc),
            "mean_profit_factor": _mean("profit_factor", summary_b_acc),
            "n_trades": n_trades_b,
            "stop_exit_share": _mean("stop_exit_share", summary_b_acc),
            "tp_exit_share": _mean("tp_exit_share", summary_b_acc),
        },
        "paired_diff": diff,
        "verdict": verdict,
        "notes": [
            "这是出场规则的 A/B 归因实验，不是新策略准入：它回答「止损纪律是否优于纯死叉」，"
            "不改变「策略整体无显著正超额」的证据状态。",
            "本实验计 1 次 evaluation 类试验（不参与参数族规模），已按试验登记簿口径登记。",
            "费用按 config trading 全额计入；佣金最低 5 元按一手摊薄近似。",
        ],
    }

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: payload[k] for k in ("baseline", "with_stops", "paired_diff", "verdict")}, ensure_ascii=False, indent=2))
    print(f"\n已写入 {out}")

    if args.record:
        row, created = record_trial(
            script="scripts/validate_exits.py",
            kind="evaluation",
            family="exit-ab",
            account="exit-ab",
            strategy="dual-ma-with-stops",
            params={"stop_atr": 1.5, "min_stop_pct": 0.02, "tp_ladder": [[3.0, 0.33], [6.0, 0.33]]},
            window=[args.start, str(date.today())],
            metrics={
                "mean_diff": diff.get("mean_diff"),
                "t": diff.get("t"),
                "p_one_sided": diff.get("p_one_sided"),
                "n_pairs": diff.get("n_pairs"),
                "verdict": verdict,
            },
            n_obs=len(returns_a),
            note="出场规则 A/B：止损纪律 vs 纯死叉（同入场，只比出场）",
        )
        print(f"试验登记：{'新增' if created else '已存在'} trial_id={row['trial_id']}")


if __name__ == "__main__":
    main()
