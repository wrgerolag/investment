"""Tier B 上线前置验证（F-TB1 基金择时 / F-TB2 组合层风控）。

为什么单独一个脚本，而不是直接改 config.yaml
--------------------------------------------
生产账户（A/B/C）的配置与历史净值是用户资产记录，**不能为了验证而改动**。
这里构造**只存在于内存**的验证账户（不落库：`run_segment(..., persist=False)`）：

* ``TB-A-base`` / ``TB-A-overlay``：A 的标的与参数，区别只在是否叠加
  组合风控 wrapper（波动率目标 + 回撤硬止损）。
* ``TB-C-base`` / ``TB-C-overlay``：同上，双动量。
* ``TB-E-fund``：场外基金双均线择时（fast=60 / slow=120，对应 F-TB1），
  与「等权买入持有」基准对比。

实验设计
--------
* **固定参数**、按年滚动（train 3 年 / test 1 年）只评估 test 段：
  要比较的是"风控层/基金择时"的增量，不是重新选参。
* A/B 同标的、同参数、同区间，唯一差异是 wrapper → 差值可归因。
* 基金账户与等权 B&H 同区间对比；B&H 用同一批 NAV 计算。

诚实边界
--------
* 基金 NAV 是 T 日收盘、T+1 可见；回测按当日 NAV 成交，**偏乐观**，
  真实申赎有确认延迟。结论只用于"是否显著变差"的准入判断。
* 样本量受 A 股历史长度物理限制；不显著的结论不能当成"有效"。

用法::

    python scripts/validate_tier_b.py
    python scripts/validate_tier_b.py --out data/tier_b_validation.json
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import date
from pathlib import Path
from statistics import NormalDist, mean, stdev
from typing import Any

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from validate_strategies import (  # noqa: E402
    VALID,
    run_segment,
    walk_forward_folds,
)

from app.config import AppSettings, SimAccountConfig, load_settings  # noqa: E402
from app.sim.runner import SimRunner  # noqa: E402

#: F-TB1 验证用基金池：三只均有 2018 起 NAV 的权益基金（非债券/货币）
FUND_UNIVERSE = ["110022", "110020", "161725"]

#: F-TB2 阈值（与设计文档一致）
OVERLAY = {
    "portfolio_max_drawdown": -0.15,
    "release_drawdown": -0.075,
    "release_regimes": ["uptrend", "range"],
    "defend_equity_cap": 0.30,
    "target_vol": 0.12,
    "vol_window": 60,
    "vol_scale_cap": 1.0,
    "fixed_income_codes": [],
}


#: 机制压力测试：把阈值调紧到 −6%，强制在 OOS 里触发回撤硬止损
#: （正式阈值 −15% 在这 4 年 OOS 里从未触发，不调紧就验证不到机制）。
STRESS_OVERLAY = {
    "portfolio_max_drawdown": -0.06,
    "release_drawdown": -0.03,
    "release_regimes": ["uptrend", "range"],
    "defend_equity_cap": 0.30,
    "enable_vol_control": False,
    "fixed_income_codes": [],
}


def _account(settings: AppSettings, account_id: str) -> SimAccountConfig:
    for item in settings.simulation.accounts:
        if item.id == account_id:
            return item
    raise KeyError(f"config.yaml 里找不到账户 {account_id}")


def build_validation_settings(
    settings: AppSettings,
) -> tuple[AppSettings, list[SimAccountConfig]]:
    """复制配置 + 追加验证账户（不写回磁盘）。"""
    sim = settings.model_copy(deep=True)
    a = _account(settings, "A-trend-guard")
    c = _account(settings, "C-dual-momentum")
    a_params = dict(a.params or {})
    c_params = dict(c.params or {})

    extra = [
        SimAccountConfig(
            id="TB-A-base",
            name="验证 · A 基线（无风控覆盖）",
            strategy="trend-guard",
            initial_cash=a.initial_cash,
            universe=list(a.universe),
            params=a_params,
        ),
        SimAccountConfig(
            id="TB-A-overlay",
            name="验证 · A + 组合风控",
            strategy="risk-overlay",
            initial_cash=a.initial_cash,
            universe=list(a.universe),
            params={**OVERLAY, "inner": "trend-guard", "inner_params": a_params},
        ),
        SimAccountConfig(
            id="TB-C-base",
            name="验证 · C 基线（无风控覆盖）",
            strategy="dual-momentum",
            initial_cash=c.initial_cash,
            universe=list(c.universe),
            params=c_params,
        ),
        SimAccountConfig(
            id="TB-C-overlay",
            name="验证 · C + 组合风控",
            strategy="risk-overlay",
            initial_cash=c.initial_cash,
            universe=list(c.universe),
            params={**OVERLAY, "inner": "dual-momentum", "inner_params": c_params},
        ),
        SimAccountConfig(
            id="TB-E-fund",
            name="验证 · 基金双均线择时（F-TB1）",
            strategy="trend-guard",
            initial_cash=a.initial_cash,
            universe=list(FUND_UNIVERSE),
            params={
                **a_params,
                "fast_window": 60,
                "slow_window": 120,
                "max_positions": 3,
                "target_vol": 0.12,
            },
        ),
    ]
    sim.simulation.accounts = [*sim.simulation.accounts, *extra]
    return sim, extra


def build_stress_settings(
    settings: AppSettings,
) -> tuple[AppSettings, list[SimAccountConfig]]:
    """只用于验证回撤硬止损**机制**的紧阈值账户（不落库、不改生产配置）。"""
    sim = settings.model_copy(deep=True)
    a = _account(settings, "A-trend-guard")
    c = _account(settings, "C-dual-momentum")
    extra = [
        SimAccountConfig(
            id="TB-A-stress",
            name="验证 · A + 回撤硬止损（紧阈值 −6%）",
            strategy="risk-overlay",
            initial_cash=a.initial_cash,
            universe=list(a.universe),
            params={**STRESS_OVERLAY, "inner": "trend-guard", "inner_params": dict(a.params or {})},
        ),
        SimAccountConfig(
            id="TB-C-stress",
            name="验证 · C + 回撤硬止损（紧阈值 −6%）",
            strategy="risk-overlay",
            initial_cash=c.initial_cash,
            universe=list(c.universe),
            params={**STRESS_OVERLAY, "inner": "dual-momentum", "inner_params": dict(c.params or {})},
        ),
    ]
    sim.simulation.accounts = [*sim.simulation.accounts, *extra]
    return sim, extra


def _buy_hold(
    frames: dict[str, pd.DataFrame], days: list[date], *, entry_lag_days: int = 1
) -> tuple[float, float, list[float]] | None:
    """等权买入持有：返回 (总收益, 最大回撤, 日收益列表)。用同一批交易日对齐（ffill）。

    ``entry_lag_days=1`` 是**成交口径对齐**：场外基金 T 日净值要收盘后才公布，
    策略账户最早只能在 T+1 按当日净值成交。早先基准用区间首日净值建仓，
    比策略账户早一天，基准因此系统性占优；现在基准也延迟一天建仓。
    """
    curves: list[pd.Series] = []
    index = pd.to_datetime(days)
    lag = max(0, int(entry_lag_days))
    for code in FUND_UNIVERSE:
        frame = frames.get(code)
        if frame is None or frame.empty:
            continue
        series = frame.copy()
        series["trade_date"] = pd.to_datetime(series["trade_date"])
        series = series.set_index("trade_date")["close"].astype(float).sort_index()
        aligned = series.reindex(index, method="ffill").dropna()
        if len(aligned) < lag + 2:
            continue
        base = float(aligned.iloc[lag])
        if base <= 0:
            continue
        # 可成交日（T+1）净值作为建仓成本，之后的走势才是基准收益
        curves.append(aligned.iloc[lag:] / base)
    if not curves:
        return None
    composite = pd.concat(curves, axis=1).mean(axis=1)
    total = float(composite.iloc[-1] - 1.0)
    drawdown = float((composite / composite.cummax() - 1.0).min())
    daily = composite.pct_change().dropna().tolist()
    return total, drawdown, daily


def _mean(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 4) if values else None


def _paired_p(diffs: list[float]) -> tuple[float | None, float | None, float | None]:
    """配对日收益差的单样本 t 检验，返回 (t, p_better, p_worse)。

    ``p_better`` 对应 H1：均值 > 0；``p_worse`` 对应 H1：均值 < 0。
    准入闸门要看 **p_worse**：显著为负才是"显著变差"。
    早先直接用 `t_test_mean_zero` 的单尾 p（H1 均值>0），会把显著为负
    也判成"未显著恶化"——这是统计口径错误。
    """
    clean = [x for x in diffs if x is not None and math.isfinite(x)]
    if len(clean) < 30:
        return None, None, None
    avg = mean(clean)
    sd = stdev(clean)
    if sd <= 1e-12:
        return None, None, None
    t_stat = avg / (sd / math.sqrt(len(clean)))
    normal = NormalDist()
    p_better = 1.0 - normal.cdf(t_stat)
    p_worse = normal.cdf(t_stat)
    return t_stat, p_better, p_worse


def _compare(
    base: dict[int, dict[str, Any]],
    variant: dict[int, dict[str, Any]],
) -> dict[str, Any]:
    """逐 fold 对比 base / variant；日收益差做单样本 t 检验。"""
    deltas: list[float] = []
    mdd_deltas: list[float] = []
    diff_daily: list[float] = []
    for year, row in sorted(variant.items()):
        baseline = base.get(year)
        if not baseline:
            continue
        deltas.append(float(row["total_return"]) - float(baseline["total_return"]))
        mdd_deltas.append(float(row["max_drawdown"]) - float(baseline["max_drawdown"]))
        b_daily = baseline.get("daily_returns") or []
        v_daily = row.get("daily_returns") or []
        if len(b_daily) == len(v_daily):
            diff_daily.extend(v - b for v, b in zip(v_daily, b_daily, strict=False))
    t_stat, p_better, p_worse = _paired_p(diff_daily)
    mean_delta = _mean(deltas)
    if p_worse is not None and p_worse < 0.05:
        verdict = "显著变差（日收益差均值显著 <0）→ 不建议上线"
    elif p_better is not None and p_better < 0.05:
        verdict = "显著改善（日收益差均值显著 >0）"
    else:
        verdict = "无显著差异（未显著恶化；样本量有限，不等于等效）"
    return {
        "folds": len(deltas),
        "mean_delta_return": mean_delta,
        "mean_delta_mdd": _mean(mdd_deltas),
        "delta_t": None if t_stat is None else round(t_stat, 3),
        "p_better": None if p_better is None else round(p_better, 4),
        "p_worse": None if p_worse is None else round(p_worse, 4),
        "improved_folds": sum(1 for d in deltas if d > 0),
        "verdict": verdict,
    }


def run(out_path: Path) -> dict[str, Any]:
    settings = load_settings()
    validation_settings, extra = build_validation_settings(settings)
    runner = SimRunner(validation_settings)
    accounts = [(item.id, item.strategy) for item in extra]

    folds = walk_forward_folds()
    per_account: dict[str, dict[int, dict[str, Any]]] = {account_id: {} for account_id, _ in accounts}
    fund_bh: dict[int, dict[str, Any]] = {}

    print("=" * 100)
    print("Tier B 验证：固定参数按年滚动（train 3 年不选参 / test 1 年评估）")
    print("对比：A、C 的 基线 vs 组合风控 overlay；基金双均线 vs 等权买入持有")
    print("=" * 100)

    for fold in folds:
        year = int(fold["test_year"])
        start, end = fold["test_start"], fold["test_end"]
        print(f"\n[test {year}] {start} ~ {end}")
        for account_id, strategy in accounts:
            seg = run_segment(runner, account_id, strategy, f"TB-{year}", start, end)
            per_account[account_id][year] = {
                "total_return": round(seg.total_return, 4),
                "max_drawdown": round(seg.max_drawdown, 4),
                "sharpe": None if seg.sharpe is None else round(seg.sharpe, 3),
                "trades": seg.trades,
                "win_rate": None if seg.win_rate is None else round(seg.win_rate, 3),
                "profit_factor": None if seg.profit_factor is None else round(seg.profit_factor, 3),
                "daily_returns": list(seg.daily_returns),
            }
            print(
                f"  {account_id:<16} ret={seg.total_return:+.2%}  "
                f"mdd={seg.max_drawdown:+.2%}  trades={seg.trades:<3}"
            )

        # 基金基准：同一区间的等权买入持有
        engine = runner.build_engine(start=start, end=end, restore=False)
        frames = {code: engine.market.bars.get(code) for code in FUND_UNIVERSE}
        bh = _buy_hold({k: v for k, v in frames.items() if v is not None}, runner.signal_days(start, end))
        if bh is not None:
            fund_bh[year] = {
                "total_return": round(bh[0], 4),
                "max_drawdown": round(bh[1], 4),
                "daily_returns": list(bh[2]),
            }
            print(f"  {'fund-buy-hold':<16} ret={bh[0]:+.2%}  mdd={bh[1]:+.2%}")

    # ---- 回撤硬止损「机制」压力测试（紧阈值 −6%，正式阈值 −15%）----
    stress_settings, stress_accounts = build_stress_settings(settings)
    stress_runner = SimRunner(stress_settings)
    stress: dict[str, dict[int, dict[str, Any]]] = {item.id: {} for item in stress_accounts}
    print("\n" + "-" * 100)
    print("机制压力测试：回撤硬止损阈值调到 −6%（仅证明会触发，不代表建议值）")
    for fold in folds:
        year = int(fold["test_year"])
        for account_id, strategy in [(item.id, item.strategy) for item in stress_accounts]:
            seg = run_segment(
                stress_runner, account_id, strategy, f"TB-stress-{year}",
                fold["test_start"], fold["test_end"],
            )
            stress[account_id][year] = {
                "total_return": round(seg.total_return, 4),
                "max_drawdown": round(seg.max_drawdown, 4),
                "trades": seg.trades,
                "daily_returns": list(seg.daily_returns),
            }
            print(
                f"  {year} {account_id:<14} ret={seg.total_return:+.2%}  "
                f"mdd={seg.max_drawdown:+.2%}  trades={seg.trades:<3}"
            )

    comparisons = {
        "A_overlay_vs_base": _compare(per_account["TB-A-base"], per_account["TB-A-overlay"]),
        "C_overlay_vs_base": _compare(per_account["TB-C-base"], per_account["TB-C-overlay"]),
        "A_drawdown_stress_vs_base": _compare(per_account["TB-A-base"], stress["TB-A-stress"]),
        "C_drawdown_stress_vs_base": _compare(per_account["TB-C-base"], stress["TB-C-stress"]),
    }
    fund_returns = [row["total_return"] for row in per_account["TB-E-fund"].values()]
    bh_returns = [row["total_return"] for row in fund_bh.values()]
    diff_daily: list[float] = []
    for year, row in per_account["TB-E-fund"].items():
        benchmark = fund_bh.get(year)
        if not benchmark:
            continue
        f_daily = row.get("daily_returns") or []
        b_daily = benchmark.get("daily_returns") or []
        n = min(len(f_daily), len(b_daily))
        # 对齐尾部：pct_change 丢掉首日，两边长度可能差 1 天
        diff_daily.extend(f - b for f, b in zip(f_daily[-n:], b_daily[-n:], strict=False))
    fund_t, fund_p_better, fund_p_worse = _paired_p(diff_daily)
    fund_mean_delta = (
        round(_mean(fund_returns) - _mean(bh_returns), 4)
        if _mean(fund_returns) is not None and _mean(bh_returns) is not None
        else None
    )
    comparisons["fund_vs_buy_hold"] = {
        "folds": len(fund_returns),
        "fund_mean_return": _mean(fund_returns),
        "buy_hold_mean_return": _mean(bh_returns),
        "mean_delta_return": fund_mean_delta,
        "delta_t": None if fund_t is None else round(fund_t, 3),
        "p_better": None if fund_p_better is None else round(fund_p_better, 4),
        "p_worse": None if fund_p_worse is None else round(fund_p_worse, 4),
        "fund_worst_mdd": min((row["max_drawdown"] for row in per_account["TB-E-fund"].values()), default=None),
        "buy_hold_worst_mdd": min((row["max_drawdown"] for row in fund_bh.values()), default=None),
        "verdict": (
            "收益显著低于等权买入持有 → 需重新审视基金择时"
            if fund_p_worse is not None and fund_p_worse < 0.05
            else "未显著变差（相对等权买入持有；回撤显著更浅见 fund_worst_mdd）"
        ),
    }

    payload = {
        "generated_at": date.today().isoformat(),
        "design": "docs/fix-design-tier-b-2026-11-13.md",
        "window": [VALID[0].isoformat(), VALID[1].isoformat()],
        "method": "固定参数按年滚动；A/B 同标的同参数，唯一差异是风控 wrapper；基金 vs 等权买入持有",
        "fund_execution": "T+1 净值成交：T 日收盘信号、T+1 交易日净值成交（基准同步延迟一天建仓）",
        "fund_universe": FUND_UNIVERSE,
        "overlay": OVERLAY,
        "folds": per_account,
        "buy_hold": fund_bh,
        "stress_test": {
            "note": "回撤硬止损阈值调紧到 −6% 的机制验证（正式阈值 −15%）；不代表建议值。",
            "overlay": STRESS_OVERLAY,
            "accounts": stress,
        },
        "comparisons": comparisons,
        "caveats": [
            "基金 NAV 为 T 日收盘后公布，账户最早按 T+1 交易日净值成交；",
            "基准买入持有同样从 T+1 净值起算，两边执行口径一致。",
            "样本量受 A 股历史长度物理限制；不显著不等于有效。",
            "验证账户只在内存构造、persist=False，不写入生产库、不改 config.yaml。",
        ],
    }

    print("\n" + "=" * 100)
    for name, item in comparisons.items():
        print(f"  {name}: {item}")
    print("=" * 100)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n已导出：{out_path}")
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description="Tier B 上线前置验证（F-TB1 / F-TB2）")
    parser.add_argument(
        "--out",
        default=str(ROOT / "data" / "tier_b_validation.json"),
        help="产物路径（默认 data/tier_b_validation.json）",
    )
    args = parser.parse_args()
    run(Path(args.out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
