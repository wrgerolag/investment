"""参数扫描、样本外验证与容量曲线。

为什么单独一个模块
------------------
单次回测回答的是「这段区间、这组参数赚不赚钱」。要判断一个策略能不能用，
还得回答三个问题：

* 参数换一组还赚不赚（参数敏感性，run_grid）
* 换一段时间还赚不赚（时间外推，walk_forward）
* 资金放大十倍还赚不赚（容量，capacity_curve）

后两个问题决定了前面那次「漂亮回测」是真本事还是过拟合。参数扫描会消耗
参数搜索自由度，所以每一次扫描都要登记进 app.analysis.trials 的登记簿，
否则多重检验的族规模会被系统性低估。
"""

from __future__ import annotations

import itertools
import json
from collections.abc import Callable, Mapping, Sequence
from datetime import date
from pathlib import Path
from typing import Any

from app.analysis.trials import KIND_EVALUATION, KIND_PARAM_TRIAL, record_trial
from app.bt.engine import run_backtest
from app.bt.universe import UniverseSpec
from app.data.calendar import get_calendar

REPORT_DIR = Path("data/reports")
TRIAL_SCRIPT = "afc bt sweep"
METRIC_KEYS = (
    "final_equity",
    "total_return",
    "cagr",
    "volatility",
    "sharpe",
    "max_drawdown",
    "days",
    "n_trades",
    "n_rejected",
    "total_fee",
    "fee_bps",
)

ProgressFn = Callable[[int, int, dict[str, Any], dict[str, Any]], None]


# ---------------------------------------------------------------------------
# 网格
# ---------------------------------------------------------------------------


def expand_grid(grid: Mapping[str, Sequence[Any]] | None) -> list[dict[str, Any]]:
    """把 {参数: [取值...]} 展开成参数组合；空网格返回一个空组合。"""
    if not grid:
        return [{}]
    keys = list(grid)
    values = [list(grid[key]) for key in keys]
    for key, items in zip(keys, values, strict=True):
        if not items:
            raise ValueError(f"参数 {key} 的候选值为空")
    return [dict(zip(keys, combo, strict=True)) for combo in itertools.product(*values)]


def _metrics(result) -> dict[str, Any]:
    summary = dict(result.summary or {})
    row: dict[str, Any] = {"run_id": result.run_id}
    for key in METRIC_KEYS:
        row[key] = summary.get(key)
    return row


def _score(row: Mapping[str, Any], key: str) -> float:
    value = row.get(key)
    try:
        number = float(value)
    except (TypeError, ValueError):
        return float("-inf")
    if number != number:  # NaN
        return float("-inf")
    return number


# ---------------------------------------------------------------------------
# 参数扫描
# ---------------------------------------------------------------------------


def run_grid(
    settings=None,
    *,
    start: date,
    end: date,
    policy: str,
    grid: Mapping[str, Sequence[Any]] | None = None,
    params: Mapping[str, Any] | None = None,
    cash: float = 1_000_000.0,
    benchmark: str = "510300",
    participation: float = 0.05,
    universe_spec: UniverseSpec | None = None,
    engine=None,
    progress: ProgressFn | None = None,
    family: str | None = None,
    register: bool = True,
    prefix: str = "sweep",
) -> list[dict[str, Any]]:
    """逐个参数组合跑回测，返回每组的指标与 run_id。

    grid 里的同名参数会覆盖 params（基座参数），因此可以写
    params={"top_k": 20} 再扫 grid={"top_k": [10, 20, 30]}。
    """
    combos = expand_grid(grid)
    base = dict(params or {})
    rows: list[dict[str, Any]] = []
    family_name = family or f"bt:{policy}"
    window = [start.isoformat(), end.isoformat()]
    total = len(combos)
    for index, combo in enumerate(combos, start=1):
        merged = {**base, **combo}
        result = run_backtest(
            settings,
            cash=cash,
            start=start,
            end=end,
            policy=policy,
            params=merged,
            benchmark=benchmark,
            participation=participation,
            name=f"{prefix}-{policy}-{index:02d}",
            universe_spec=universe_spec,
            engine=engine,
        )
        metrics = _metrics(result)
        row = {"combo": combo, "params": merged, **metrics}
        rows.append(row)
        if register:
            record_trial(
                script=TRIAL_SCRIPT,
                kind=KIND_PARAM_TRIAL,
                family=family_name,
                account="bt",
                strategy=policy,
                params=merged,
                window=window,
                metrics={key: metrics.get(key) for key in METRIC_KEYS},
                n_obs=metrics.get("days"),
                note=f"参数扫描 {index}/{total}",
            )
        if progress is not None:
            progress(index, total, merged, metrics)
    return rows


def sort_rows(rows: Sequence[Mapping[str, Any]], key: str = "sharpe") -> list[dict[str, Any]]:
    """按指标从好到坏排序（缺值排最后）。"""
    return sorted(rows, key=lambda row: _score(row, key), reverse=True)


# ---------------------------------------------------------------------------
# walk-forward
# ---------------------------------------------------------------------------


def _fold_windows(days: Sequence[date], folds: int) -> list[tuple[list[date], list[date]]]:
    """把交易日切成「扩张训练窗 + 连续测试窗」。

    第 k 折训练集是 days[:k*span+span]，测试集是紧随其后的 span 个交易日；
    最后一折把剩余交易日全部作为测试集。返回 [(train_days, test_days), ...]。
    """
    if folds < 1:
        raise ValueError("folds 至少为 1")
    size = len(days)
    if size < (folds + 1) * 60:
        raise ValueError(f"区间只有 {size} 个交易日，不足以切 {folds} 折")
    span = size // (folds + 1)
    windows: list[tuple[list[date], list[date]]] = []
    for k in range(folds):
        train_end = (k + 1) * span
        test_end = size if k == folds - 1 else (k + 2) * span
        windows.append((list(days[:train_end]), list(days[train_end:test_end])))
    return windows


def walk_forward(
    settings=None,
    *,
    start: date,
    end: date,
    policy: str,
    grid: Mapping[str, Sequence[Any]] | None = None,
    params: Mapping[str, Any] | None = None,
    folds: int = 3,
    select: str = "sharpe",
    min_train_days: int = 252,
    cash: float = 1_000_000.0,
    benchmark: str = "510300",
    participation: float = 0.05,
    universe_spec: UniverseSpec | None = None,
    engine=None,
    progress: ProgressFn | None = None,
    register: bool = True,
    family: str | None = None,
) -> dict[str, Any]:
    """滚动样本外验证：每折在训练窗选参，再到紧随的测试窗实测。"""
    from app.db import get_engine

    engine = engine or get_engine(settings)
    cal = get_calendar(engine=engine, start=start, end=end)
    days = cal.trading_days(start, end)
    windows = _fold_windows(days, folds)
    family_name = family or f"bt:{policy}:wf"
    fold_rows: list[dict[str, Any]] = []

    for index, (train_days, test_days) in enumerate(windows, start=1):
        if len(train_days) < min_train_days:
            fold_rows.append(
                {
                    "fold": index,
                    "status": "skipped",
                    "reason": f"训练窗只有 {len(train_days)} 个交易日",
                    "train_start": train_days[0].isoformat() if train_days else None,
                    "train_end": train_days[-1].isoformat() if train_days else None,
                    "test_start": test_days[0].isoformat() if test_days else None,
                    "test_end": test_days[-1].isoformat() if test_days else None,
                }
            )
            continue
        train_rows = run_grid(
            settings,
            start=train_days[0],
            end=train_days[-1],
            policy=policy,
            grid=grid,
            params=params,
            cash=cash,
            benchmark=benchmark,
            participation=participation,
            universe_spec=universe_spec,
            engine=engine,
            progress=progress,
            family=family_name,
            register=register,
            prefix=f"wf{index}-train",
        )
        best = sort_rows(train_rows, select)[0]
        test_result = run_backtest(
            settings,
            cash=cash,
            start=test_days[0],
            end=test_days[-1],
            policy=policy,
            params=best["params"],
            benchmark=benchmark,
            participation=participation,
            name=f"wf{index}-test-{policy}",
            universe_spec=universe_spec,
            engine=engine,
        )
        test_metrics = _metrics(test_result)
        if register:
            record_trial(
                script=TRIAL_SCRIPT,
                kind=KIND_EVALUATION,
                family=family_name,
                account="bt",
                strategy=policy,
                params=best["params"],
                window=[test_days[0].isoformat(), test_days[-1].isoformat()],
                metrics={key: test_metrics.get(key) for key in METRIC_KEYS},
                n_obs=test_metrics.get("days"),
                note=f"walk-forward 第 {index} 折测试",
            )
        fold_rows.append(
            {
                "fold": index,
                "status": "done",
                "train_start": train_days[0].isoformat(),
                "train_end": train_days[-1].isoformat(),
                "test_start": test_days[0].isoformat(),
                "test_end": test_days[-1].isoformat(),
                "n_train": len(train_days),
                "n_test": len(test_days),
                "best_params": best["params"],
                "train": {key: best.get(key) for key in METRIC_KEYS},
                "test": test_metrics,
            }
        )

    done = [row for row in fold_rows if row["status"] == "done"]
    summary = {
        "policy": policy,
        "folds": len(fold_rows),
        "done_folds": len(done),
        "select": select,
        "mean_test_return": _mean([row["test"].get("total_return") for row in done]),
        "mean_test_sharpe": _mean([row["test"].get("sharpe") for row in done]),
        "positive_folds": sum(1 for row in done if (row["test"].get("total_return") or 0) > 0),
        "distinct_param_sets": len({json.dumps(row["best_params"], sort_keys=True, default=str) for row in done}),
    }
    return {
        "policy": policy,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "folds": fold_rows,
        "summary": summary,
    }


def _mean(values: Sequence[Any]) -> float | None:
    numbers = [float(value) for value in values if isinstance(value, (int, float))]
    if not numbers:
        return None
    return round(sum(numbers) / len(numbers), 6)


# ---------------------------------------------------------------------------
# 容量
# ---------------------------------------------------------------------------


def capacity_curve(
    settings=None,
    *,
    start: date,
    end: date,
    policy: str,
    cash_levels: Sequence[float] = (1_000_000.0, 10_000_000.0, 100_000_000.0),
    params: Mapping[str, Any] | None = None,
    benchmark: str = "510300",
    participation: float = 0.05,
    universe_spec: UniverseSpec | None = None,
    engine=None,
    progress: ProgressFn | None = None,
    register: bool = False,
) -> list[dict[str, Any]]:
    """同一策略、同一区间，只改初始资金，看收益与未成交笔数怎么衰减。"""
    rows: list[dict[str, Any]] = []
    levels = [float(value) for value in cash_levels]
    for index, cash in enumerate(levels, start=1):
        result = run_backtest(
            settings,
            cash=cash,
            start=start,
            end=end,
            policy=policy,
            params=dict(params or {}),
            benchmark=benchmark,
            participation=participation,
            name=f"cap-{policy}-{int(cash)}",
            universe_spec=universe_spec,
            engine=engine,
        )
        metrics = _metrics(result)
        rows.append({"cash": cash, **metrics})
        if progress is not None:
            progress(index, len(levels), {"cash": cash}, metrics)
    if rows:
        base = rows[0].get("total_return")
        for row in rows:
            row["return_delta_vs_base"] = (
                round((row.get("total_return") or 0) - (base or 0), 6) if base is not None else None
            )
    if register and rows:
        for row in rows:
            record_trial(
                script=TRIAL_SCRIPT,
                kind=KIND_PARAM_TRIAL,
                family=f"bt:{policy}:capacity",
                account="bt",
                strategy=policy,
                params={**(params or {}), "cash": row["cash"]},
                window=[start.isoformat(), end.isoformat()],
                metrics={key: row.get(key) for key in METRIC_KEYS},
                n_obs=row.get("days"),
                note="容量曲线",
            )
    return rows


# ---------------------------------------------------------------------------
# 输出
# ---------------------------------------------------------------------------


def _pct(value: Any) -> str:
    if value is None or not isinstance(value, (int, float)):
        return "-"
    return f"{float(value) * 100:.2f}%"


def _num(value: Any, digits: int = 2) -> str:
    if value is None or not isinstance(value, (int, float)):
        return "-"
    return f"{float(value):.{digits}f}"


def _param_text(params: Mapping[str, Any]) -> str:
    if not params:
        return "(默认)"
    return ", ".join(f"{key}={value}" for key, value in params.items())


def grid_markdown(rows: Sequence[Mapping[str, Any]], *, title: str, key: str = "sharpe") -> str:
    lines = [f"## {title}", ""]
    lines.append("| # | 参数 | 累计 | CAGR | 夏普 | 回撤 | 费用拖累 | 成交 | 未成交 | run_id |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for index, row in enumerate(sort_rows(rows, key), start=1):
        lines.append(
            "| {i} | {p} | {ret} | {cagr} | {sharpe} | {mdd} | {fee} | {n} | {rej} | {run} |".format(
                i=index,
                p=_param_text(row.get("params") or row.get("combo") or {}),
                ret=_pct(row.get("total_return")),
                cagr=_pct(row.get("cagr")),
                sharpe=_num(row.get("sharpe")),
                mdd=_pct(row.get("max_drawdown")),
                fee=_num(row.get("fee_bps")),
                n=row.get("n_trades"),
                rej=row.get("n_rejected"),
                run=row.get("run_id"),
            )
        )
    return "\n".join(lines)


def walk_forward_markdown(payload: Mapping[str, Any]) -> str:
    summary = payload.get("summary") or {}
    lines = ["## Walk-forward（滚动样本外）", ""]
    lines.append(
        "参数按训练窗内的 {sel} 选优，再到紧随的测试窗实测；"
        "训练窗从起点扩张，不偷看未来。".format(sel=summary.get("select", "sharpe"))
    )
    lines.append("")
    lines.append("| 折 | 训练窗 | 测试窗 | 选中参数 | 测试累计 | 测试夏普 | 测试回撤 |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- |")
    for row in payload.get("folds") or []:
        if row.get("status") != "done":
            lines.append(
                f"| {row.get('fold')} | {row.get('train_start')}~{row.get('train_end')} |"
                f" {row.get('test_start')}~{row.get('test_end')} | 跳过 | - | - | - |"
            )
            continue
        test = row.get("test") or {}
        lines.append(
            "| {fold} | {ts}~{te} | {ss}~{se} | {p} | {ret} | {sharpe} | {mdd} |".format(
                fold=row.get("fold"),
                ts=row.get("train_start"),
                te=row.get("train_end"),
                ss=row.get("test_start"),
                se=row.get("test_end"),
                p=_param_text(row.get("best_params") or {}),
                ret=_pct(test.get("total_return")),
                sharpe=_num(test.get("sharpe")),
                mdd=_pct(test.get("max_drawdown")),
            )
        )
    lines.append("")
    lines.append(
        "汇总：{done}/{folds} 折完成，测试窗平均累计 {ret}、平均夏普 {sharpe}，"
        "正收益 {pos} 折，选中参数 {uniq} 种。".format(
            done=summary.get("done_folds"),
            folds=summary.get("folds"),
            ret=_pct(summary.get("mean_test_return")),
            sharpe=_num(summary.get("mean_test_sharpe")),
            pos=summary.get("positive_folds"),
            uniq=summary.get("distinct_param_sets"),
        )
    )
    return "\n".join(lines)


def capacity_markdown(rows: Sequence[Mapping[str, Any]], *, policy: str = "") -> str:
    lines = ["## 容量曲线", ""]
    lines.append("同一策略、同一区间，只改初始资金：收益衰减越快，容量越小。")
    lines.append("")
    lines.append("| 初始资金 | 累计 | CAGR | 夏普 | 回撤 | 费用拖累 | 成交 | 未成交 | 相对基准资金 |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for row in rows:
        lines.append(
            "| {cash} | {ret} | {cagr} | {sharpe} | {mdd} | {fee} | {n} | {rej} | {delta} |".format(
                cash=f"{float(row.get('cash') or 0):,.0f}",
                ret=_pct(row.get("total_return")),
                cagr=_pct(row.get("cagr")),
                sharpe=_num(row.get("sharpe")),
                mdd=_pct(row.get("max_drawdown")),
                fee=_num(row.get("fee_bps")),
                n=row.get("n_trades"),
                rej=row.get("n_rejected"),
                delta=_pct(row.get("return_delta_vs_base")),
            )
        )
    return "\n".join(lines)


def write_outputs(
    payload: Mapping[str, Any],
    *,
    markdown: str,
    prefix: str,
    out_dir: Path | str = REPORT_DIR,
) -> dict[str, Path]:
    """把一次扫描的 JSON 与 Markdown 写到报告目录，返回路径。"""
    from datetime import datetime

    directory = Path(out_dir)
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    base = directory / f"{prefix}_{stamp}"
    json_path = base.with_suffix(".json")
    md_path = base.with_suffix(".md")
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    header = f"# {prefix}\n\n生成时间 {stamp}\n\n"
    md_path.write_text(header + markdown + "\n", encoding="utf-8")
    return {"json": json_path, "markdown": md_path}


__all__ = [
    "capacity_curve",
    "capacity_markdown",
    "expand_grid",
    "grid_markdown",
    "run_grid",
    "sort_rows",
    "walk_forward",
    "walk_forward_markdown",
    "write_outputs",
]
