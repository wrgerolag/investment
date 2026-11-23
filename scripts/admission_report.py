"""生成准入报告：三态判定 + 无内部最优 + 参数一致性（不依赖数据库）。

用法::

    python scripts/admission_report.py
    python scripts/admission_report.py --no-backfill
    python scripts/admission_report.py --out data/admission_report.json

只读 ``data/validation.json`` / ``data/selected_params.json`` / ``config.yaml``，
写一个新的 ``data/admission_report.json``，不覆盖任何既有产物。
"""

from __future__ import annotations

import argparse
import json
import statistics
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys_path_added = False


def _ensure_import_path() -> None:
    global sys_path_added
    if sys_path_added:
        return
    import sys

    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    sys_path_added = True


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _backfill(validation: dict, wf: dict | None) -> dict:
    """把历史试验补进登记簿（幂等）。

    * 单轮 27 组：从 ``validation.sensitivity`` 逐条登记；
    * 旧 walk-forward：当时没逐条记录，按「测试年数 × 27」补一个整族估计。
    """
    _ensure_import_path()
    from app.analysis import trials as registry

    before = registry.cumulative_family_size()
    records = validation.get("sensitivity") or []
    created = 0
    if records:
        created += registry.record_scan(
            records,
            family="legacy:sensitivity",
            script="validate_strategies.py(backfill)",
        )
    estimate_created = 0
    if wf:
        years = sorted({int(f["test_year"]) for f in wf.get("folds") or []})
        if years:
            _, is_new = registry.record_family_estimate(
                family="legacy:walk_forward_scan",
                count=len(years) * 27,
                source="validate_strategies.py(backfill)",
                note=f"旧 walk-forward {years[0]}~{years[-1]}，"
                f"{len(years)} 个测试年 × 27 组，当时未逐条登记",
            )
            estimate_created = int(is_new)
    after = registry.cumulative_family_size()
    return {
        "n_before": before["n_total"],
        "n_after": after["n_total"],
        "enumerated_added": created,
        "estimate_added": estimate_created,
        "breakdown": after,
    }


def _n_years(validation: dict) -> float:
    train = validation.get("train_window")
    if not train:
        return 3.0
    start, end = date.fromisoformat(train[0]), date.fromisoformat(train[1])
    return max((end - start).days / 365.25, 1e-9)


def _pct(value: object) -> str:
    """百分比展示；None 用破折号而不是 0.00%，避免"缺失"被读成"零收益"。"""
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "—"
    return f"{number * 100:+.2f}%"


def _num(value: object, digits: int = 3) -> str:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "—"
    return f"{number:.{digits}f}"


def _baseline_comparison(
    panel: dict | None,
    *,
    project_sharpe: float | None,
    mode: str = "close",
) -> list[str]:
    """把「本项目被验证参数的夏普」放进公开战法基准盘里定位（B1）。

    为什么准入报告要带这一段
    ------------------------
    单看夏普 0.35 或 -0.05 是没有含义的数字：没有分母，就无法回答
    "这算不算有点用"。基准盘给出的是同一区间、同一成本模型的
    「一条普通公开战法的典型战绩」——低于这个水平时，任何进一步调参
    都是在优化噪声；高于它，才谈得上"值得提交评审"（且仍必须过 DSR）。

    Args:
        panel: `data/baseline_panel.json` 的内容；None 表示还没生成。
        project_sharpe: 本项目被验证参数的夏普中位数（缺失则只打印基准）。
        mode: 成交口径（close / next_open）。

    口径只有一处：`app/analysis/benchmark.py`。日报、准入报告、页面共用它，
    避免出现「日报说跑赢了、准入报告说没跑赢」这种自相矛盾。
    """
    from app.analysis.benchmark import summary_lines

    return summary_lines(panel, project_sharpe=project_sharpe, mode=mode)


def main() -> int:
    parser = argparse.ArgumentParser(description="多重检验准入报告（U1）")
    parser.add_argument("--validation", default=str(ROOT / "data" / "validation.json"))
    parser.add_argument("--selected", default=str(ROOT / "data" / "selected_params.json"))
    parser.add_argument("--walk-forward", default=str(ROOT / "data" / "walk_forward.json"))
    parser.add_argument("--config", default=str(ROOT / "config.yaml"))
    parser.add_argument("--out", default=str(ROOT / "data" / "admission_report.json"))
    parser.add_argument("--baseline", default=str(ROOT / "data" / "baseline_panel.json"))
    parser.add_argument("--baseline-mode", default="close", choices=("close", "next_open"))
    parser.add_argument("--no-backfill", action="store_true", help="不补登历史试验")
    args = parser.parse_args()

    _ensure_import_path()
    from app.analysis import admission
    from app.analysis import trials as registry

    validation = _load(Path(args.validation))
    selected = _load(Path(args.selected)).get("params") or {}
    wf_path = Path(args.walk_forward)
    wf = _load(wf_path) if wf_path.is_file() else None

    backfill = {"skipped": True}
    if not args.no_backfill:
        backfill = _backfill(validation, wf)

    records = validation.get("sensitivity") or []
    cumulative = registry.cumulative_family_size()
    n_years = _n_years(validation)
    train = validation.get("train_window")

    report = admission.build_report(
        sensitivity_records=records,
        selected_params=selected,
        n_trials=cumulative["n_total"],
        n_years=n_years,
        window=(date.fromisoformat(train[0]), date.fromisoformat(train[1])) if train else None,
        config_path=Path(args.config),
        extra={"trial_family": cumulative, "backfill": backfill},
    )

    sharpes = [float(r["sharpe"]) for r in records if r.get("sharpe") is not None]
    baseline_path = Path(args.baseline)
    panel = _load(baseline_path) if baseline_path.is_file() else None
    baseline_lines = _baseline_comparison(
        panel,
        project_sharpe=statistics.median(sharpes) if sharpes else None,
        mode=args.baseline_mode,
    )
    report["baseline_panel"] = {
        "path": str(baseline_path),
        "available": panel is not None,
        "mode": args.baseline_mode,
        "lines": baseline_lines,
    }

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    # 终端摘要：三态逐条列出，避免只看一个词
    verdict = report["admission"]
    print("=" * 84)
    print(f"准入判定：{verdict['verdict_label']}")
    print(f"族规模 N={cumulative['n_total']}（明细 {cumulative['n_enumerated']} + 估计 {cumulative['n_estimated_only']}）")
    print(f"噪声基准 SR0={verdict['sr0']}  DSR={verdict['dsr']}  "
          f"可检测夏普下限={verdict['power']['min_detectable_sharpe']}")
    for reason in verdict["reasons"]:
        print(f"  · {reason}")

    if sharpes:
        print(f"27 档夏普：均值 {statistics.fmean(sharpes):.3f}，"
              f"标准差 {statistics.stdev(sharpes):.3f}，最好 {max(sharpes):.3f}")
    print("\n无内部最优：")
    for item in report["no_internal_optimum"]:
        if not item["internal_optimum"]:
            print(f"  · {item['account']}/{item['param']}：{item['label']}"
                  f"（中选 {item['winner']}，极差 {item['spread_total_return']:.4f}）")

    consistency = report["selected_vs_config"]
    print("\n参数一致性：")
    if consistency["warning"]:
        print(f"  [警告] {consistency['warning']}")
    else:
        print("  被验证参数与生产配置一致")

    print("\n公开战法基准盘（B1）：")
    for line in baseline_lines:
        print(f"  {line}")

    print(f"\n已导出：{out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
