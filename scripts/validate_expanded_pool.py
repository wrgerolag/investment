"""扩池影子实验：C 双动量 2 只池 vs 多资产扩展池（不落库、不改生产配置）。

为什么是"影子实验"
------------------
扩池会改变策略行为、使既有验证失效，所以**绝不直接改 config.yaml**。
这里构造只存在于内存的验证账户（`run_segment(persist=False)`），对比：

* ``XP-C-orig``：C 现有池 [159915, 588000]（2 只，参数已被诊断不可识别）；
* ``XP-C-expanded``：同一套参数，池扩展为
  [159915, 588000, 510300, 510500, 518880, 513100, 511010]
  （A股宽基 ×2 + 黄金 + 纳指 + 国债 —— 股/金/海外/债四类低相关资产，
  数据已在库且已同步到最新交易日）。

同时重测「参数可识别性」：`top_n`(1/2/3) 与 `switch_buffer`(0/0.02/0.05)
在原池三档结果完全相同（`unidentifiable_in_universe`）；扩池后若档位差
仍为 0，说明瓶颈不在池子；若差值显著拉开，说明扩池确实解锁了参数空间。

诚实边界
--------
* 影子账户按当日收盘成交（与 validation.json 同口径，偏乐观的已知问题）；
* 全区间单段评估，不是样本外——**本实验不构成任何晋级证据**，只回答
  「扩池是否值得进入前向纸面跟踪」；
* 扩池引入 513100/513500（QDII，T+0 交易、汇率敞口）与 511010（国债），
  这些标的的交易特征与 A 股 ETF 不同，实盘执行细节未建模。

用法::

    python scripts/validate_expanded_pool.py --out data/expanded_pool_validation.json
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from validate_strategies import run_segment  # noqa: E402

from app.config import SimAccountConfig, load_settings  # noqa: E402
from app.sim.runner import SimRunner  # noqa: E402

ORIG_POOL = ["159915", "588000"]
#: 多资产扩展池：权益宽基 / 黄金 / 海外股 / 国债（低相关资产覆盖）
EXPANDED_POOL = ["159915", "588000", "510300", "510500", "518880", "513100", "511010"]

#: 参数可识别性重测网格（与 admission_report 的历史网格一致）
TOP_N_GRID = [1, 2, 3]
BUFFER_GRID = [0.0, 0.02, 0.05]


def _base_params(settings) -> dict[str, Any]:  # noqa: ANN001
    account = next(a for a in settings.simulation.accounts if a.id == "C-dual-momentum")
    return dict(account.params or {})


def _shadow_settings(settings, pools: dict[str, list[str]]) -> SimRunner:  # noqa: ANN001
    sim = settings.model_copy(deep=True)
    base = _base_params(settings)
    accounts = []
    for account_id, universe in pools.items():
        accounts.append(
            SimAccountConfig(
                id=account_id,
                name=f"影子 · {account_id}",
                strategy="dual-momentum",
                initial_cash=20000.0,
                universe=list(universe),
                params=dict(base),
            )
        )
    sim.simulation.accounts = accounts
    return SimRunner(sim), {a.id: a for a in accounts}


def _metrics_of(runner: SimRunner, account_id: str, start, end) -> dict[str, Any] | None:  # noqa: ANN001
    result = run_segment(runner, account_id, "dual-momentum", "full", start, end)
    if result.days == 0:
        return None
    return {
        "total_return": float(result.total_return),
        "annual_return": result.annual_return,
        "max_drawdown": float(result.max_drawdown),
        "sharpe": result.sharpe,
        "trades": int(result.trades),
        "win_rate": result.win_rate,
        "profit_factor": result.profit_factor,
        "t_stat": result.t_stat,
        "p_value": result.p_value,
    }


def _param_sweep(
    runner: SimRunner,
    account_id: str,
    base_params: dict[str, Any],
    start,
    end,
) -> dict[str, Any]:
    """在影子账户上扫 top_n / switch_buffer，看档位差是否被扩池拉开。"""
    rows: list[dict[str, Any]] = []
    for param, grid in (("top_n", TOP_N_GRID), ("switch_buffer", BUFFER_GRID)):
        returns: list[float] = []
        for value in grid:
            override = {**base_params, param: value}
            result = run_segment(
                runner, account_id, "dual-momentum", f"sweep_{param}={value}", start, end,
                params_override=override,
            )
            total = None if result.days == 0 else float(result.total_return)
            returns.append(total)
            rows.append(
                {
                    "param": param,
                    "value": value,
                    "total_return": total,
                    "sharpe": result.sharpe,
                    "max_drawdown": float(result.max_drawdown) if result.days else None,
                }
            )
        valid = [r for r in returns if r is not None]
        spread = (max(valid) - min(valid)) if len(valid) >= 2 else None
        rows.append(
            {
                "param": param,
                "value": "spread",
                "total_return": spread,
                "identifiable": None if spread is None else spread > 1e-9,
            }
        )
    return {"rows": rows}


def main() -> None:
    parser = argparse.ArgumentParser(description="扩池影子实验（不落库、不改配置）")
    parser.add_argument("--out", default="data/expanded_pool_validation.json")
    parser.add_argument("--years", type=int, default=6, help="回看年数（起点 = 今天 - N 年）")
    args = parser.parse_args()

    settings = load_settings()
    end = date.today()
    start = end - timedelta(days=int(args.years * 365.25))
    base_params = _base_params(settings)
    print(f"窗口：{start} ~ {end}；C 基础参数：{base_params}")

    runner, accounts = _shadow_settings(settings, {"XP-C-orig": ORIG_POOL, "XP-C-expanded": EXPANDED_POOL})
    for account_id in accounts:
        print(f"  运行 {account_id}（池 {len(accounts[account_id].universe)} 只）…")

    metrics_orig = _metrics_of(runner, "XP-C-orig", start, end)
    metrics_exp = _metrics_of(runner, "XP-C-expanded", start, end)

    print("  参数可识别性重测（扩展池）…")
    sweep = _param_sweep(runner, "XP-C-expanded", base_params, start, end)
    print("  参数可识别性重测（原池对照）…")
    sweep_orig = _param_sweep(runner, "XP-C-orig", base_params, start, end)

    def _spread(block: dict[str, Any], param: str) -> float | None:
        for row in block["rows"]:
            if row["param"] == param and row["value"] == "spread":
                return row["total_return"]
        return None

    spread_topn = _spread(sweep, "top_n")
    spread_buffer = _spread(sweep, "switch_buffer")
    spread_topn_orig = _spread(sweep_orig, "top_n")
    spread_buffer_orig = _spread(sweep_orig, "switch_buffer")

    def _compare(key: str) -> dict[str, Any]:
        a = None if metrics_orig is None else metrics_orig.get(key)
        b = None if metrics_exp is None else metrics_exp.get(key)
        delta = None if (a is None or b is None) else b - a
        return {"orig": a, "expanded": b, "delta": delta}

    summary = {
        "generated_at": date.today().isoformat(),
        "window": [start.isoformat(), end.isoformat()],
        "pools": {"orig": ORIG_POOL, "expanded": EXPANDED_POOL},
        "base_params": base_params,
        "metrics": {
            key: _compare(key)
            for key in ("total_return", "max_drawdown", "sharpe", "trades")
        },
        "identifiability": {
            "orig_top_n_spread": spread_topn_orig,
            "orig_switch_buffer_spread": spread_buffer_orig,
            "expanded_top_n_spread": spread_topn,
            "expanded_switch_buffer_spread": spread_buffer,
            "note": "spread=0 表示多档结果完全相同（参数不可识别）；>0 表示档位有真实差异",
        },
        "sweep_expanded": sweep["rows"],
        "sweep_orig": sweep_orig["rows"],
        "notes": [
            "影子账户，persist=False，不写库、不改 config.yaml。",
            "全区间单段评估，非样本外——本实验不构成晋级证据，只回答「扩池是否值得进入前向纸面」。",
            "513100/513500 为 QDII（T+0、汇率敞口），511010 为国债 ETF：交易特征与 A 股 ETF 不同，实盘执行未建模。",
        ],
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(summary, ensure_ascii=False, indent=2, default=str), encoding="utf-8")

    print("\n=== 结果 ===")
    for key, block in summary["metrics"].items():
        print(f"  {key}: 原池 {block['orig']} → 扩展池 {block['expanded']}（差 {block['delta']}）")
    print(
        f"  可识别性：top_n 档位差 {spread_topn_orig} → {spread_topn}；"
        f"switch_buffer 档位差 {spread_buffer_orig} → {spread_buffer}"
    )
    print(f"已写入 {out}")


if __name__ == "__main__":
    main()
