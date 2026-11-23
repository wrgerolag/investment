"""端到端演示：自主选基 → 生成可执行方案（建仓/定投/止盈）。

用法：
    python scripts/demo_plan.py                # 用库里已有的标的池与净值
    python scripts/demo_plan.py --size 100000  # 指定组合规模
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.analysis.action_plan import ActionPlanBuilder, ActionSettings  # noqa: E402
from app.analysis.screener import InstrumentScreener, ScreenSettings  # noqa: E402
from app.config import load_settings  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="自主选基与可执行方案演示")
    parser.add_argument("--size", type=float, default=200000.0, help="假设组合规模（元）")
    parser.add_argument("--no-nav", action="store_true", help="跳过 NAV 精算（快，但无风险指标）")
    parser.add_argument("--categories", default="权益指数,固收,商品,货币")
    args = parser.parse_args()

    settings = load_settings()
    categories = [c.strip() for c in args.categories.split(",") if c.strip()]

    print("=" * 92)
    print(f"第一步：自主筛选（类别：{categories}）")
    print("=" * 92)
    screener = InstrumentScreener(settings, ScreenSettings())
    report = screener.run(categories=categories, with_nav=not args.no_nav)
    print(f"  扫描 {report.scanned} 个通过粗筛的候选，精算后保留 {report.priced} 个")
    for note in report.notes:
        print(f"  · {note}")
    if report.rejected_reasons:
        print("  剔除原因统计：")
        for reason, count in sorted(report.rejected_reasons.items(), key=lambda x: -x[1])[:5]:
            print(f"    {count:>4d} 个：{reason}")

    for category, items in report.candidates.items():
        if not items:
            continue
        print(f"\n  【{category}】{len(items)} 个候选")
        for i, cand in enumerate(items, 1):
            risk = f"  ⚠ {cand.risks[0][:46]}" if cand.risks else ""
            print(
                f"    {i}. {cand.code} {cand.name[:30]:32s} 分 {cand.score:6.1f}"
                + (f" 回撤 {cand.max_drawdown:.1%} 夏普 {cand.sharpe:.2f}"
                   if cand.max_drawdown is not None else "")
            )
            if risk:
                print(f"       {risk}")

    print()
    print("=" * 92)
    print(f"第二步：可执行方案（假设组合规模 {args.size:,.0f} 元）")
    print("=" * 92)
    builder = ActionPlanBuilder(settings, ActionSettings(portfolio_size=args.size))
    plan = builder.run(candidates=report.candidates)

    print(f"  市场温度：{plan.market_score}   仓位建议：{plan.position_advice}")
    print(f"  类别预算：{', '.join(f'{k} {v:.0%}' for k, v in plan.budget.items())}")
    print()

    groups = [
        ("建仓（首笔）", "open"),
        ("定投计划", "dca"),
        ("止盈", "take_profit"),
        ("持有/观察", ("hold", "watch")),
    ]
    for label, action in groups:
        if isinstance(action, tuple):
            items = [i for i in plan.items if i.action in action]
        else:
            items = plan.by_action(action)
        if not items:
            continue
        print(f"  ── {label}（{len(items)} 条）")
        for item in items[:10]:
            print(f"     {item.render()}")
            print(f"       理由：{item.reason[:110]}")
            if item.risk:
                print(f"       风险：{item.risk[:110]}")
        print()

    print("  说明：")
    for note in plan.notes:
        print(f"    · {note}")
    print("  风险：")
    for risk in plan.risks:
        print(f"    · {risk}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
