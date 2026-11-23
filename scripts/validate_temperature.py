"""F08-5：市场温度分档的**有效性验证**（walk-forward）。

为什么做
--------
温度目前参与仓位硬约束，但从未被证明「有信息量」。本脚本用已回填的
``market_score`` 表做样本外检验：按 ``position_advice`` 档位统计未来
20 / 60 个交易日基准（沪深300）的收益、回撤分布与胜率，并与「恒定均衡档」
基线对比，给出 ``verdict``：

* ``pass``：按档位调仓的收益显著优于恒定均衡基线（双尾 |t| > 1.96 且均值为正）；
* ``fail``：显著劣于基线；
* ``inconclusive``：样本不足或差异不显著（未知一律 fail-closed，不静默放行）。

**未显著优于基线前，温度应降级为展示信息**（由 ``temperature_gate_enabled``
配置项控制，本脚本不写配置）。

诚实标注
--------
* 仓位映射是假设值；配置节 ``scoring.cash_by_regime`` 存在时按 ``1 - cash``
  近似换算，否则用内置默认并显式标注来源。
* 未来回撤按收盘价计算（未用盘中低点），是近似口径。
* ``--dry-run`` 或数据库不可用时优雅降级：产出结构完整、``verdict=inconclusive``
  的结果并标注「样本不足，未计入结论」，不抛异常、退出码 0。

用法::
    python scripts/validate_temperature.py --out data/temperature_validation.json
    python scripts/validate_temperature.py --dry-run --out data/temperature_validation.json
"""

from __future__ import annotations

import argparse
import bisect
import json
import math
import sys
from datetime import date
from pathlib import Path
from statistics import mean, stdev
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
# 以 `python scripts/xxx.py` 直接运行时，脚本目录在 sys.path 而项目根不在，
# 延迟导入 app.* 会失败（会被降级分支误判为「数据库不可用」），故显式补上。
sys.path.insert(0, str(ROOT))

#: 温度档位 -> 权益仓位（内置假设；可被 scoring.cash_by_regime 覆盖）。
DEFAULT_REGIME_EQUITY: dict[str, float] = {
    "进攻": 0.90,
    "均衡": 0.60,
    "防守": 0.30,
    "attack": 0.90,
    "balance": 0.60,
    "defend": 0.30,
}
#: 恒定基线档位
BASELINE_REGIME = "均衡"
#: 未来观察窗口（交易日）
DEFAULT_HORIZONS = [20, 60]
#: 判定所需的最小可用观测数（少于此一律 inconclusive）
DEFAULT_MIN_SAMPLES = 30
#: 基准代码（沪深300）
DEFAULT_BENCHMARK = "000300"
#: 研究台账 subject
TRIAL_SUBJECT = "temperature_effectiveness"
#: verdict 合法取值（与 app.analysis.event_eval.VALID_VERDICTS 对齐的子集）
VALID_VERDICTS = frozenset({"pass", "fail", "inconclusive"})


def _norm_cdf(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def _t_stat(values: list[float]) -> float | None:
    """单样本 t 统计量；样本 < 30 或零方差时返回 None（不给结论）。"""
    clean = [v for v in values if v is not None and math.isfinite(v)]
    if len(clean) < 30:
        return None
    sd = stdev(clean)
    if sd <= 1e-12:
        return None
    return mean(clean) / (sd / math.sqrt(len(clean)))


def decide_verdict(diffs: list[float], usable_samples: int, min_samples: int) -> str:
    """按「策略收益 − 恒定均衡基线收益」的配对差值判定 verdict（纯函数，可测）。

    未知一律 fail-closed：样本不足、t 不可算、差异不显著 → ``inconclusive``。
    """
    if usable_samples < min_samples:
        return "inconclusive"
    t = _t_stat(diffs)
    if t is None:
        return "inconclusive"
    clean = [v for v in diffs if v is not None and math.isfinite(v)]
    diff_mean = mean(clean) if clean else 0.0
    if t > 1.96 and diff_mean > 0:
        return "pass"
    if t < -1.96 and diff_mean < 0:
        return "fail"
    return "inconclusive"


def _regime_equity(settings: Any) -> tuple[dict[str, float], str]:
    """可选读取 ``scoring.cash_by_regime``（缺则用内置默认）。

    配置节由主代理添加，这里用 ``getattr`` 可选读取，绝不假设字段一定存在。
    ``cash_by_regime`` 是三档目标现金，按 ``equity = 1 - cash`` 近似换算
    （未拆分固收，标注为近似）。
    """
    scoring = getattr(settings, "scoring", None)
    cash_by = getattr(scoring, "cash_by_regime", None) or getattr(settings, "cash_by_regime", None)
    if not isinstance(cash_by, dict) or not cash_by:
        return dict(DEFAULT_REGIME_EQUITY), "内置假设（scoring.cash_by_regime 未配置）"
    mapping = {"进攻": "attack", "均衡": "balance", "防守": "defend"}
    out = dict(DEFAULT_REGIME_EQUITY)
    for cn, en in mapping.items():
        cash = cash_by.get(en)
        if cash is None:
            continue
        try:
            equity = max(0.0, min(1.0, 1.0 - float(cash)))
        except (TypeError, ValueError):
            continue
        out[cn] = equity
        out[en] = equity
    return out, "scoring.cash_by_regime（equity=1-cash 近似，未拆分固收）"


def future_window(bars: list[dict], start_idx: int, horizon: int) -> dict | None:
    """从基准序列第 ``start_idx`` 根起，未来 ``horizon`` 个交易日的收益与最大回撤。

    ``start_idx`` 为观测日（含）在 bars 中的位置；未来从下一交易日开始。
    回撤按收盘价/区间内滚动最高收盘价计算（近似，未用盘中低点）。
    未来数据不足 ``horizon`` 根时返回 None。
    """
    if start_idx < 0 or start_idx + horizon >= len(bars):
        return None
    base = float(bars[start_idx]["close"])
    if base <= 0:
        return None
    peak = base
    max_dd = 0.0
    for j in range(start_idx + 1, start_idx + 1 + horizon):
        close = float(bars[j]["close"])
        peak = max(peak, close)
        max_dd = min(max_dd, close / peak - 1.0)
    end = float(bars[start_idx + horizon]["close"])
    return {"return": end / base - 1.0, "max_drawdown": max_dd}


def _quantile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round(q * (len(ordered) - 1)))))
    return round(ordered[idx], 4)


def evaluate(
    observations: list[dict],
    bars: list[dict],
    horizons: list[int],
    regime_equity: dict[str, float],
    min_samples: int,
) -> dict:
    """核心评估（纯函数，不碰数据库）：按档位统计 + 基线对比 + walk-forward。

    Args:
        observations: ``[{"trade_date": date, "regime": str}, ...]``。
        bars: 基准行情 ``[{"trade_date": date, "close": float, ...}, ...]``，升序。
    """
    baseline_eq = regime_equity.get(BASELINE_REGIME, 0.60)
    bar_dates = [b["trade_date"] for b in bars]

    def equity_of(regime: str) -> float:
        return regime_equity.get(regime, regime_equity.get(BASELINE_REGIME, 0.60))

    per_horizon: dict[str, Any] = {}
    all_diffs: list[float] = []
    usable_total = 0
    insufficient_future = 0
    unknown_regime: set[str] = set()

    for horizon in horizons:
        buckets: dict[str, list[dict]] = {}
        baseline_rows: list[dict] = []
        horizon_diffs: list[float] = []
        for obs in observations:
            idx = bisect.bisect_left(bar_dates, obs["trade_date"])
            if idx >= len(bars):
                insufficient_future += 1
                continue
            window = future_window(bars, idx, horizon)
            if window is None:
                insufficient_future += 1
                continue
            regime = str(obs["regime"])
            if regime not in regime_equity:
                unknown_regime.add(regime)
            eq = equity_of(regime)
            strategy_ret = eq * window["return"]
            baseline_ret = baseline_eq * window["return"]
            diff = strategy_ret - baseline_ret
            row = {
                "regime": regime,
                "return": window["return"],
                "max_drawdown": window["max_drawdown"],
                "strategy_return": strategy_ret,
                "baseline_return": baseline_ret,
                "strategy_drawdown": eq * window["max_drawdown"],
                "baseline_drawdown": baseline_eq * window["max_drawdown"],
                "diff": diff,
                "win": window["return"] > 0,
            }
            buckets.setdefault(regime, []).append(row)
            baseline_rows.append(row)
            horizon_diffs.append(diff)
            all_diffs.append(diff)
            usable_total += 1

        by_regime: dict[str, Any] = {}
        for regime, rows in buckets.items():
            returns = [r["return"] for r in rows]
            dds = [r["strategy_drawdown"] for r in rows]
            by_regime[regime] = {
                "samples": len(rows),
                "mean_return": round(mean(returns), 4) if returns else None,
                "win_rate": round(sum(1 for r in rows if r["win"]) / len(rows), 4) if rows else None,
                "mean_drawdown": round(mean(dds), 4) if dds else None,
                "drawdown_p50": _quantile(dds, 0.5),
                "drawdown_p90": _quantile(dds, 0.9),
                "sufficient": len(rows) >= min_samples,
                "note": "样本不足，未计入结论" if len(rows) < min_samples else "",
            }
        baseline_returns = [r["baseline_return"] for r in baseline_rows]
        baseline_dds = [r["baseline_drawdown"] for r in baseline_rows]
        t = _t_stat(horizon_diffs)
        p_value = None if t is None else round(2.0 * (1.0 - _norm_cdf(abs(t))), 4)
        per_horizon[str(horizon)] = {
            "by_regime": by_regime,
            "baseline": {
                "samples": len(baseline_rows),
                "mean_return": round(mean(baseline_returns), 4) if baseline_returns else None,
                "win_rate": round(sum(1 for r in baseline_rows if r["win"]) / len(baseline_rows), 4)
                if baseline_rows
                else None,
                "mean_drawdown": round(mean(baseline_dds), 4) if baseline_dds else None,
                "note": "恒定按均衡档权益仓位持有，不随温度调整",
            },
            "comparison": {
                "diff_mean": round(mean(horizon_diffs), 4) if horizon_diffs else None,
                "t_stat": None if t is None else round(t, 3),
                "p_value_two_sided": p_value,
                "significant": t is not None and abs(t) > 1.96,
            },
        }

    # walk-forward：按自然年切 fold，逐年给出样本数（不做跨年拟合，档位是给定标签）
    folds: dict[str, int] = {}
    years: list[int] = []
    for obs in observations:
        year = obs["trade_date"].year if hasattr(obs["trade_date"], "year") else int(str(obs["trade_date"])[:4])
        folds[str(year)] = folds.get(str(year), 0) + 1
        years.append(year)
    walk_forward = {
        "folds": [{"year": y, "observations": n} for y, n in sorted(folds.items())],
        "fold_count": len(folds),
        "span_years": [min(years), max(years)] if years else [],
        "note": "按自然年切分；档位是已回填标签，不存在跨 fold 的参数拟合",
    }

    verdict = decide_verdict(all_diffs, usable_total, min_samples)
    notes: list[str] = []
    if usable_total < min_samples:
        notes.append("样本不足，未计入结论（usable_samples < min_samples）")
    if insufficient_future:
        notes.append(f"{insufficient_future} 条观测因未来行情不足未计入（诚实标注，不补空）")
    if unknown_regime:
        notes.append(f"出现未映射档位 {sorted(unknown_regime)}，已按均衡档近似处理")
    if len(folds) < 2:
        notes.append("walk-forward 年份不足 2 个，结论受单段行情影响，按 inconclusive 处理更稳妥")
    notes.append("未来回撤按收盘价近似计算；仓位映射为假设值；未显著优于基线前应降级为展示信息")

    return {
        "verdict": verdict,
        "usable_samples": usable_total,
        "sample_sufficient": usable_total >= min_samples,
        "min_samples": min_samples,
        "horizons": horizons,
        "per_horizon": per_horizon,
        "walk_forward": walk_forward,
        "notes": notes,
    }


def _degraded_payload(reason: str, horizons: list[int]) -> dict:
    """无 DB / dry-run 时的结构完整空结果（未知 fail-closed）。"""
    return {
        "generated_at": date.today().isoformat(),
        "subject": TRIAL_SUBJECT,
        "benchmark": DEFAULT_BENCHMARK,
        "horizons": horizons,
        "regime_equity": dict(DEFAULT_REGIME_EQUITY),
        "regime_equity_source": "内置假设（无 DB，未读取配置）",
        "verdict": "inconclusive",
        "usable_samples": 0,
        "sample_sufficient": False,
        "min_samples": DEFAULT_MIN_SAMPLES,
        "per_horizon": {},
        "walk_forward": {"folds": [], "fold_count": 0, "span_years": []},
        "notes": [
            "样本不足，未计入结论",
            reason,
            "温度有效性未被验证，按 fail-closed 应保持 temperature_gate_enabled=false",
        ],
        "trial_recorded": False,
        "degraded": True,
        "degraded_reason": reason,
    }


def _evaluate_with_db(args: argparse.Namespace, horizons: list[int]) -> dict:
    """连库跑评估并（可选）登记 research_trial。所有 DB 访问集中在此函数。"""
    from sqlalchemy import text

    from app.config import load_settings
    from app.db import get_engine

    settings = load_settings()
    engine = get_engine(settings)
    regime_equity, equity_source = _regime_equity(settings)

    observations: list[dict] = []
    bars: list[dict] = []
    with engine.connect() as conn:
        ms_rows = conn.execute(
            text("SELECT trade_date, position_advice FROM market_score ORDER BY trade_date")
        ).fetchall()
        for row in ms_rows:
            observations.append({"trade_date": row[0], "regime": str(row[1] or BASELINE_REGIME)})
        bar_rows = conn.execute(
            text(
                "SELECT trade_date, close, high, low FROM daily_bars "
                "WHERE code = :code ORDER BY trade_date"
            ),
            {"code": args.benchmark},
        ).fetchall()
        seen: set[Any] = set()
        for row in bar_rows:
            day = row[0]
            if day in seen:  # 同一天多复权口径时只取第一行
                continue
            seen.add(day)
            bars.append(
                {"trade_date": day, "close": float(row[1]), "high": float(row[2]), "low": float(row[3])}
            )

    result = evaluate(observations, bars, horizons, regime_equity, args.min_samples)
    payload = {
        "generated_at": date.today().isoformat(),
        "subject": TRIAL_SUBJECT,
        "benchmark": args.benchmark,
        "horizons": horizons,
        "regime_equity": regime_equity,
        "regime_equity_source": equity_source,
        "market_score_rows": len(observations),
        "benchmark_bars": len(bars),
        **result,
        "trial_recorded": False,
        "degraded": False,
        "degraded_reason": None,
    }

    if args.record:
        try:
            from app.analysis.event_eval import record_trial

            trial_id = record_trial(
                settings,
                hypothesis="市场温度分档调仓相对恒定均衡基线是否有显著超额收益",
                subject=TRIAL_SUBJECT,
                config={"benchmark": args.benchmark, "horizons": horizons, "min_samples": args.min_samples},
                result={
                    "verdict": result["verdict"],
                    "usable_samples": result["usable_samples"],
                    "per_horizon": result["per_horizon"],
                },
                verdict=result["verdict"],
                notes="；".join(result["notes"])[:2000],
            )
            payload["trial_recorded"] = True
            payload["trial_id"] = trial_id
        except Exception as exc:  # noqa: BLE001 - 台账登记失败不影响产物，只降级标注
            payload["notes"] = [*payload["notes"], f"research_trial 登记失败（降级）：{type(exc).__name__}"]
            payload["trial_recorded"] = False
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description="F08-5 市场温度有效性验证（walk-forward）")
    parser.add_argument(
        "--out", default="data/temperature_validation.json", help="结果 JSON 输出路径"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="不连数据库，直接产出 inconclusive 空结果（离线/测试用）"
    )
    parser.add_argument(
        "--no-record", dest="record", action="store_false",
        help="不登记 research_trial（默认有 DB 时登记）",
    )
    parser.add_argument(
        "--benchmark", default=DEFAULT_BENCHMARK, help="基准代码（默认沪深300 000300）"
    )
    parser.add_argument(
        "--horizons", nargs="+", type=int, default=DEFAULT_HORIZONS,
        help="未来观察交易日窗口（默认 20 60）",
    )
    parser.add_argument(
        "--min-samples", type=int, default=DEFAULT_MIN_SAMPLES,
        help="判定所需最小可用观测数（少于此一律 inconclusive）",
    )
    parser.set_defaults(record=True)
    args = parser.parse_args()
    horizons = [int(h) for h in args.horizons]

    if args.dry_run:
        payload = _degraded_payload("dry-run：未连接数据库，样本不足，未计入结论", horizons)
    else:
        try:
            payload = _evaluate_with_db(args, horizons)
        except Exception as exc:  # noqa: BLE001 - 无 DB / SQLite 镜像 / 查询失败均优雅降级
            payload = _degraded_payload(
                f"数据库不可用或查询失败（{type(exc).__name__}）：{str(exc)[:200]}", horizons
            )

    out = Path(args.out)
    if not out.is_absolute():
        out = ROOT / out
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    print("=" * 88)
    print("市场温度有效性验证（walk-forward，基准=沪深300）")
    print("=" * 88)
    print(f"  verdict：{payload['verdict']}   可用观测：{payload['usable_samples']}")
    print(f"  样本充足：{payload['sample_sufficient']}   台账已登记：{payload['trial_recorded']}")
    if payload.get("degraded"):
        print(f"  降级原因：{payload.get('degraded_reason')}")
    for note in payload.get("notes", []):
        print(f"  · {note}")
    print(f"\n已导出：{out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
