"""选股/选基评分因子的横截面 IC 检验（可复现）。

为什么需要它
============
`docs/pick-logic-review-2026-11-14.md` 的 M-3 指出：`score_candidate()` 的
全部输入都是区间收益，输出是「多窗口一致性 +12 / 中期动量 +15 / 指数 +8 /
短中期不背离 +6」再减反追涨等惩罚——同一个动量因子被计了两次，方向还互相
矛盾，且**从未做过因子有效性检验**。项目自己的
`docs/win-rate-review-2026-11-13.md` 已证明 walk-forward 期望为负。

这个脚本用 `daily_bars` 的 qfq 收盘价构造历史截面，对每个截面日 t 计算：

    因子值 = t 之前 N 个交易日的收益（对应 ret_1m / ret_3m / ret_6m）
    标签   = t 之后 20 个交易日的收益
    IC     = 因子与标签的横截面 Spearman 相关系数

**数据限制（必须诚实说明）**：`universe.ret_*` 是终点快照，没有历史截面，
所以这里用的是「同一批 qfq 日线重算的等价因子」，不是线上评分的历史回放。
结论只能说明这些动量因子在本样本里有没有横截面预测力，不能替代策略回测。

用法::

    python scripts/validate_screen_factors.py --out data/screen_factor_validation.json

输出带 `generated_at`，是报告数字的唯一出处。
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pandas as pd
from sqlalchemy import text

# 从仓库根运行脚本时，Python 默认只把 scripts/ 放进 sys.path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.analysis.holdout import guard_range  # noqa: E402
from app.config import load_settings  # noqa: E402
from app.db import get_engine, read_df

#: 因子 -> 回看交易日数
FACTOR_WINDOWS: dict[str, int] = {
    "ret_1m": 20,
    "ret_3m": 60,
    "ret_6m": 120,
    "ret_1y": 240,
}
FORWARD_DAYS = 20
MIN_CROSS_SECTION = 200


def load_lifecycle(settings: Any) -> tuple[dict[str, dict[str, Any]], dict[str, int]]:
    """读每只标的的存活窗口 + 退市名录统计。

    存活窗口只用于**逐日裁剪**（某日之后退市就不该出现在该日截面），
    绝不用「今天的状态」把一只票从全部历史里删掉。
    """
    engine = get_engine(settings)
    rows = read_df(
        text(
            "SELECT code, lifecycle_status, list_date, delist_date FROM instruments "
            "WHERE asset_type IN ('stock','etf')"
        ),
        engine=engine,
    )
    windows: dict[str, dict[str, Any]] = {}
    for _, row in rows.iterrows():
        windows[str(row["code"])] = {
            "status": row["lifecycle_status"],
            "list_date": row["list_date"],
            "delist_date": row["delist_date"],
        }
    stats = read_df(
        text(
            "SELECT count(*) total, "
            "count(*) FILTER (WHERE delist_date >= DATE '2023-01-01') since_2023 "
            "FROM instrument_delistings"
        ),
        engine=engine,
    )
    bar_codes = read_df(
        text("SELECT DISTINCT code FROM daily_bars WHERE adjust='qfq'"), engine=engine
    )
    bar_set = {str(code) for code in bar_codes["code"]}
    with_bars = read_df(text("SELECT code FROM instrument_delistings"), engine=engine)
    with_bars_n = sum(1 for code in with_bars["code"].astype(str) if code in bar_set)
    info = {
        "delisted_known": int(stats.iloc[0]["total"]),
        "delisted_since_2023": int(stats.iloc[0]["since_2023"]),
        "delisted_with_bars": with_bars_n,
        "delisted_missing_bars": int(stats.iloc[0]["total"]) - with_bars_n,
    }
    return windows, info


def apply_survivorship(
    panel: pd.DataFrame, windows: dict[str, dict[str, Any]]
) -> tuple[pd.DataFrame, dict[str, int]]:
    """按 list_date / delist_date 逐日裁剪面板（不使用今天的 status 回溯）。"""
    info = {"codes_cut": 0, "cells_masked": 0}
    for code in panel.columns:
        window = windows.get(str(code))
        if not window:
            continue
        mask = pd.Series(True, index=panel.index)
        if window["list_date"] is not None:
            mask &= panel.index >= pd.Timestamp(window["list_date"])
        if window["delist_date"] is not None:
            mask &= panel.index <= pd.Timestamp(window["delist_date"])
        masked = int((~mask).sum())
        if masked:
            panel.loc[~mask, code] = float("nan")
            info["cells_masked"] += masked
            if window["delist_date"] is not None:
                info["codes_cut"] += 1
    return panel, info


def load_panel(
    settings: Any, start: str = "2023-01-01", *, survivorship: bool = True
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """读 qfq 收盘价，透视成 index=交易日 / columns=代码 的面板。"""
    frame = read_df(
        text(
            """SELECT trade_date, code, close FROM daily_bars
               WHERE adjust = 'qfq' AND close IS NOT NULL AND trade_date >= :start"""
        ),
        {"start": start},
        engine=get_engine(settings),
    )
    if frame.empty:
        return pd.DataFrame(), {"enabled": survivorship}
    frame["trade_date"] = pd.to_datetime(frame["trade_date"])
    frame["close"] = pd.to_numeric(frame["close"], errors="coerce")
    panel = frame.pivot(index="trade_date", columns="code", values="close").sort_index()
    info: dict[str, Any] = {"enabled": survivorship}
    if survivorship:
        windows, stats = load_lifecycle(settings)
        panel, cut = apply_survivorship(panel, windows)
        info.update(stats)
        info.update(cut)
        info["method"] = (
            "按 instruments.list_date / instrument_delistings.delist_date 逐日裁剪；"
            "不使用今天的 status 回溯历史"
        )
    panel = panel.dropna(axis=1, thresh=FORWARD_DAYS + 10)
    info["codes_in_panel"] = int(panel.shape[1])
    return panel, info


def cross_section_ics(panel: pd.DataFrame, max_sections: int = 12) -> list[dict[str, Any]]:
    """按固定间隔采样截面日，算每个因子的 IC。"""
    n = len(panel)
    latest_start = n - FORWARD_DAYS - 1
    earliest_start = max(FACTOR_WINDOWS.values()) + 1
    if latest_start <= earliest_start:
        return []
    step = max(1, (latest_start - earliest_start) // max_sections)
    positions = list(range(earliest_start, latest_start, step))[-max_sections:]

    rows: list[dict[str, Any]] = []
    for pos in positions:
        past = panel.iloc[pos - 1]
        future = panel.iloc[pos + FORWARD_DAYS]
        label = (future / past - 1.0).replace([math.inf, -math.inf], pd.NA).dropna()
        record: dict[str, Any] = {
            "date": panel.index[pos].date().isoformat(),
            "n": int(len(label)),
        }
        if len(label) < MIN_CROSS_SECTION:
            continue
        for name, window in FACTOR_WINDOWS.items():
            if pos - window < 0:
                record[name] = None
                continue
            base = panel.iloc[pos - window]
            factor = (past / base - 1.0).replace(
                [math.inf, -math.inf], pd.NA
            ).dropna()
            common = factor.index.intersection(label.index)
            if len(common) < MIN_CROSS_SECTION:
                record[name] = None
                continue
            ic = factor.loc[common].corr(label.loc[common], method="spearman")
            record[name] = None if ic is None or not math.isfinite(float(ic)) else round(float(ic), 4)
        rows.append(record)
    return rows


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name in FACTOR_WINDOWS:
        values = [r[name] for r in rows if r.get(name) is not None]
        if not values:
            out[name] = {"n_sections": 0, "mean_ic": None}
            continue
        mean = sum(values) / len(values)
        var = sum((v - mean) ** 2 for v in values) / max(1, len(values) - 1)
        sd = math.sqrt(var)
        t_stat = mean / (sd / math.sqrt(len(values))) if sd > 0 else 0.0
        out[name] = {
            "n_sections": len(values),
            "mean_ic": round(mean, 4),
            "std_ic": round(sd, 4),
            "t_stat": round(t_stat, 3),
            "positive_ratio": round(sum(1 for v in values if v > 0) / len(values), 3),
        }
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="检验筛选器动量因子的横截面 IC")
    parser.add_argument("--out", default="data/screen_factor_validation.json")
    parser.add_argument("--sections", type=int, default=12)
    parser.add_argument(
        "--no-survivorship",
        action="store_true",
        help="关闭「当日存活集合」校正（仅用于校正前后对照）",
    )
    args = parser.parse_args()

    # 面板从 2023-01-01 起、覆盖 2025+ holdout：只读诊断，必须显式盖章并留访问日志。
    holdout_access = guard_range(
        date(2023, 1, 1),
        date.today(),
        allow_holdout=True,
        purpose="筛选因子 IC 诊断（含 holdout 区间，只读、不选参）",
        caller="validate_screen_factors.py",
    )

    settings = load_settings()
    panel, survivorship_info = load_panel(
        settings, survivorship=not args.no_survivorship
    )
    if panel.empty:
        print("没有可用的 qfq 日线，无法检验。")
        return 1
    rows = cross_section_ics(panel, max_sections=args.sections)
    summary = summarize(rows)
    payload = {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "source": "daily_bars(adjust=qfq) 2023-01-01 起",
        "forward_days": FORWARD_DAYS,
        "min_cross_section": MIN_CROSS_SECTION,
        "survivorship": survivorship_info,
        "holdout_access": holdout_access,
        "caveat": (
            "用日线重算的等价因子，不是 universe.ret_* 的历史回放；"
            "结论只说明这些动量窗口在本样本的横截面预测力，不能替代策略回测。"
        ),
        "sections": rows,
        "summary": summary,
        "conclusion": (
            "任一因子 |t| < 2 即无显著证据支持其有横截面预测力；"
            "此时 score_candidate 的分数应被当作排序启发式，而不是预期收益估计。"
        ),
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"截面数 {len(rows)}，面板 {panel.shape[0]} 日 × {panel.shape[1]} 只")
    for name, stat in summary.items():
        print(f"  {name:8s} 平均IC {stat['mean_ic']}  t={stat.get('t_stat')}  正比例 {stat.get('positive_ratio')}")
    print(f"已写出 {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
