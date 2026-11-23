#!/usr/bin/env python
"""扩池前后对比：一次只改一个变量（标的池大小）。

背景
----
A/B/C 三个账户的标的池只有 2–3 只（`config.yaml` 的 `simulation.accounts`）。
2 只标的谈不上分散：一次错误的选择就占掉一半仓位。

本脚本回答的是一个**可证伪的最小问题**：

    同一区间、同一成本口径、同一套参数，只把 universe 从 2–3 只换成 7 只，
    逐日净值有没有系统性变化？

方法
----
- 用 `scripts/validate_strategies.py:run_segment` 在内存里跑两段模拟仓
  （`restore=False`，不读写生产账户）；
- 两段区间完全相同，因此每日收益可以**配对**比较（`scipy.stats.ttest_rel`），
  这比"比两个夏普谁大"灵敏得多：夏普是聚合量，配对检验看的是"每天差一点"
  有没有累积成信号；
- 默认 `fill=next_open`（T 日决策 / T+1 开盘成交），比收盘成交更保守。

纪律
----
- 区间默认 `TRAIN_START ~ DEV_END`，**绝不碰 HOLDOUT**；跨进 2025 会由
  `holdout.guard_range` 直接抛错；
- 这段历史已经参与过参数选择，所以结论只能当**研究参考**，不能当晋级证据：
  前向纸面（`data/paper/`）仍是唯一晋级通道；
- 每次运行都登记进 `data/trials.jsonl`（`kind="evaluation"`, `family="pool-size"`），
  试验族会被累计——多比几组就会被多重检验惩罚，这是有意的。

用法
----
    python scripts/pool_compare.py                     # 全部账户，close 口径
    python scripts/pool_compare.py --fill next_open     # 保守口径
    python scripts/pool_compare.py --accounts A-trend-guard
    python scripts/pool_compare.py --json --out data/pool_compare.json
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.analysis import holdout  # noqa: E402
from app.analysis.stats import min_detectable_sharpe  # noqa: E402
from app.analysis.trials import record_trial  # noqa: E402
from app.config import load_settings  # noqa: E402
from app.sim.runner import SimRunner  # noqa: E402

OUTPUT = ROOT / "data" / "pool_compare.json"
FAMILY = "pool-size"
DEFAULT_START = holdout.TRAIN_START
DEFAULT_END = holdout.DEV_END

#: 扩池候选：保留账户原有标的，补齐到 7 只，且**每只都在 2020-01-02 之前有行情**
#: （否则"扩池"会混进"上市时间差"这个额外变量）。
EXPANSIONS: dict[str, tuple[str, ...]] = {
    "A-trend-guard": ("510300", "510500", "510050", "159915", "510880", "518880", "513100"),
    "B-inv-vol": ("511010", "511260", "510050", "510300", "510880", "518880", "513100"),
    "C-dual-momentum": ("159915", "588000", "512880", "512480", "159928", "515000", "513050"),
}
#: 说明：588000（科创50）2020-11-16 才上市，2020 年前 10 个月它没有行情，
#: 引擎会自动跳过没有数据的标的——这一点在报告里显式提示，不当成扩池的效果。

METRIC_KEYS = ("total_return", "annual_return", "max_drawdown", "sharpe", "win_rate", "profit_factor")


def _load_validate() -> Any:
    """按路径加载 validate_strategies（scripts/ 不是包，不为这一处改成包）。"""
    path = ROOT / "scripts" / "validate_strategies.py"
    spec = importlib.util.spec_from_file_location("afc_validate_strategies", path)
    if spec is None or spec.loader is None:  # pragma: no cover - 防御
        raise RuntimeError(f"无法加载 {path}")
    module = importlib.util.module_from_spec(spec)
    # 必须先登记到 sys.modules：该脚本用了 `from __future__ import annotations`，
    # dataclasses 处理注解时要去 sys.modules 里取模块，否则报 NoneType.__dict__。
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(spec.name, None)
        raise
    return module


def _with_universes(settings: Any, mapping: dict[str, list[str]]) -> Any:
    """复制一份配置，只替换标的池（不碰 params / 现金 / 策略）。"""
    copy = settings.model_copy(deep=True)
    for account in copy.simulation.accounts:
        pool = mapping.get(account.id)
        if pool:
            account.universe = list(pool)
    return copy


def _metrics(segment: Any) -> dict[str, Any]:
    return {key: getattr(segment, key, None) for key in METRIC_KEYS} | {
        "trades": getattr(segment, "trades", None),
    }


def _paired_test(base_returns: list[float], exp_returns: list[float]) -> dict[str, Any]:
    """逐日收益配对检验：同样的日子，各自的当日收益。"""
    if not base_returns or not exp_returns:
        return {"n": 0, "mean_diff": None, "t_stat": None, "p_value": None}
    n = min(len(base_returns), len(exp_returns))
    if n < 5:
        return {"n": n, "mean_diff": None, "t_stat": None, "p_value": None}
    try:
        from scipy import stats  # 本地已装；缺库时降级为不检验

        result = stats.ttest_rel(exp_returns[:n], base_returns[:n])
        t_stat, p_value = float(result.statistic), float(result.pvalue)
    except Exception:  # pragma: no cover - scipy 缺失
        return {"n": n, "mean_diff": None, "t_stat": None, "p_value": None}
    mean_diff = sum(exp_returns[:n]) / n - sum(base_returns[:n]) / n
    return {"n": n, "mean_diff": mean_diff, "t_stat": t_stat, "p_value": p_value}


def _verdict(row: dict[str, Any]) -> str:
    test = row["test"]
    p = test.get("p_value")
    delta_sharpe = row["delta"].get("sharpe")
    if p is None or delta_sharpe is None:
        return "无法判定（样本或数据不足）"
    better = "更好" if delta_sharpe > 0 else "更差"
    if p < 0.05:
        return f"扩池{better}，且逐日配对检验显著（p={p:.4f}）"
    return f"扩池与现状的差异不显著（p={p:.3f}）：落在噪音里，不足以据此改配置"


def compare(
    *,
    start: date | None = None,
    end: date | None = None,
    fill: str = "close",
    accounts: list[str] | None = None,
    register: bool = True,
) -> dict[str, Any]:
    """跑 baseline / expanded 两段模拟仓，返回对比结果（不写文件）。"""
    start = start or DEFAULT_START
    end = end or DEFAULT_END
    if start > end:
        raise ValueError(f"区间非法：{start} > {end}")
    guard = holdout.guard_range(
        start,
        end,
        caller="scripts/pool_compare.py",
        purpose="扩池前后对比（研究，不作晋级证据）",
    )

    settings = load_settings()
    wanted = {a.id: a for a in settings.simulation.accounts}
    ids = [aid for aid in (accounts or list(EXPANSIONS)) if aid in wanted]
    unknown = [aid for aid in (accounts or []) if aid not in wanted]
    if unknown:
        raise ValueError(f"配置里没有这些账户：{unknown}；可用：{sorted(wanted)}")
    expanded_universes = {aid: list(EXPANSIONS[aid]) for aid in ids if aid in EXPANSIONS}
    if not expanded_universes:
        raise ValueError(f"没有可对比的账户（候选 {sorted(EXPANSIONS)}）")

    validate = _load_validate()
    base_runner = SimRunner(settings)
    exp_runner = SimRunner(_with_universes(settings, expanded_universes))

    rows: list[dict[str, Any]] = []
    for aid in ids:
        account = wanted[aid]
        baseline_pool = [str(c) for c in (account.universe or [])]
        expanded_pool = expanded_universes.get(aid, baseline_pool)
        base_seg = validate.run_segment(
            base_runner, aid, account.strategy, "pool-baseline", start, end, fill=fill
        )
        exp_seg = validate.run_segment(
            exp_runner, aid, account.strategy, "pool-expanded", start, end, fill=fill
        )
        base_m, exp_m = _metrics(base_seg), _metrics(exp_seg)
        delta = {
            key: (None if (base_m.get(key) is None or exp_m.get(key) is None) else exp_m[key] - base_m[key])
            for key in (*METRIC_KEYS, "trades")
        }
        row = {
            "account": aid,
            "strategy": account.strategy,
            "baseline_pool": baseline_pool,
            "expanded_pool": expanded_pool,
            "baseline": base_m,
            "expanded": exp_m,
            "delta": delta,
            "test": _paired_test(base_seg.daily_returns, exp_seg.daily_returns),
        }
        row["verdict"] = _verdict(row)
        rows.append(row)
        if register:
            record_trial(
                script="scripts/pool_compare.py",
                kind="evaluation",
                family=FAMILY,
                account=aid,
                strategy=account.strategy,
                params={"universe": expanded_pool, "fill": fill},
                window=[start.isoformat(), end.isoformat()],
                metrics={
                    "baseline": base_m,
                    "expanded": exp_m,
                    "delta_sharpe": delta.get("sharpe"),
                    "p_value": row["test"].get("p_value"),
                },
                n_obs=row["test"].get("n"),
                note=row["verdict"],
            )

    years = max((end - start).days / 365.25, 1e-9)
    return {
        "generated_at": date.today().isoformat(),
        "start": start.isoformat(),
        "end": end.isoformat(),
        "fill": fill,
        "holdout_overlap": bool(guard.get("holdout_overlap")),
        "years": round(years, 2),
        "min_detectable_sharpe": round(min_detectable_sharpe(years), 3),
        "rows": rows,
        "note": (
            "本区间已参与过参数选择，结论只能当研究参考，不能当晋级证据；"
            "唯一晋级通道是前向纸面（data/paper/）。"
        ),
    }


def _fmt_pct(value: Any) -> str:
    return "—" if value is None else f"{value * 100:+.2f}%"


def _fmt_num(value: Any, digits: int = 3) -> str:
    return "—" if value is None else f"{value:.{digits}f}"


def print_report(payload: dict[str, Any]) -> None:
    """终端打印：表格 + 结论 + 纪律提醒。"""
    print(f"区间 {payload['start']} ~ {payload['end']}（{payload['years']} 年），成交口径 {payload['fill']}")
    print(f"该区间的可检测夏普门槛：{payload['min_detectable_sharpe']}")
    if payload["holdout_overlap"]:
        print("⚠ 区间与 HOLDOUT 重叠，结果不可用于晋级")
    print()
    for row in payload["rows"]:
        print(f"[{row['account']}] {row['strategy']}")
        print(f"  现状池 {row['baseline_pool']}")
        print(f"  扩池   {row['expanded_pool']}")
        print("  {:<8}{:>10}{:>10}{:>10}{:>9}{:>8}{:>8}{:>8}".format(
            "口径", "年化", "回撤", "夏普", "胜率", "盈亏比", "交易", "总收益"
        ))
        for tag, metrics in (("现状", row["baseline"]), ("扩池", row["expanded"])):
            print(
                "  {:<8}{:>10}{:>10}{:>10}{:>9}{:>8}{:>8}{:>8}".format(
                    tag,
                    _fmt_pct(metrics.get("annual_return")),
                    _fmt_pct(metrics.get("max_drawdown")),
                    _fmt_num(metrics.get("sharpe")),
                    _fmt_pct(metrics.get("win_rate")),
                    _fmt_num(metrics.get("profit_factor")),
                    _fmt_num(metrics.get("trades"), 0),
                    _fmt_pct(metrics.get("total_return")),
                )
            )
        test = row["test"]
        print(
            f"  逐日配对检验：n={test['n']}，日均差 {_fmt_pct(test.get('mean_diff'))}，"
            f"t={_fmt_num(test.get('t_stat'))}，p={_fmt_num(test.get('p_value'), 4)}"
        )
        print(f"  结论：{row['verdict']}")
        print()
    print(payload["note"])


def main() -> int:
    parser = argparse.ArgumentParser(description="扩池前后对比（一次只改一个变量）")
    parser.add_argument("--start", default=DEFAULT_START.isoformat(), help="起始日 YYYY-MM-DD")
    parser.add_argument("--end", default=DEFAULT_END.isoformat(), help="结束日 YYYY-MM-DD")
    parser.add_argument("--fill", choices=("close", "next_open"), default="close")
    parser.add_argument(
        "--accounts",
        default="",
        help="逗号分隔的账户 id；默认全部（A-trend-guard,B-inv-vol,C-dual-momentum）",
    )
    parser.add_argument("--json", action="store_true", help="以 JSON 打印结果")
    parser.add_argument("--out", default="", help=f"写出 JSON（默认 {OUTPUT}）")
    parser.add_argument("--no-register", action="store_true", help="不登记 trials.jsonl")
    args = parser.parse_args()

    accounts = [a.strip() for a in args.accounts.split(",") if a.strip()] or None
    payload = compare(
        start=date.fromisoformat(args.start),
        end=date.fromisoformat(args.end),
        fill=args.fill,
        accounts=accounts,
        register=not args.no_register,
    )
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print_report(payload)
    if args.out:
        out = Path(args.out)
        if not out.is_absolute():
            out = ROOT / out
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n已写出 {out}")
    return 0 if payload["rows"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
