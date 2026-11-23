"""模拟仓引擎冒烟测试：用真实数据跑一小段，看会不会崩、结果是否合理。

不写库（persist=False），只打印每天的决策与成交，便于人工核查。
"""

from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import load_settings  # noqa: E402
from app.sim.runner import SimRunner  # noqa: E402


def main() -> int:
    start = date.fromisoformat(sys.argv[1]) if len(sys.argv) > 1 else date(2024, 1, 2)
    end = date.fromisoformat(sys.argv[2]) if len(sys.argv) > 2 else date(2024, 6, 28)
    only = sys.argv[3] if len(sys.argv) > 3 else None

    settings = load_settings()
    runner = SimRunner(settings)
    print(f"账户配置：{[(a.id, a.strategy, a.initial_cash) for a in runner.accounts()]}")
    print(f"区间：{start} ~ {end}")
    print()

    report = runner.run_backtest(start=start, end=end, persist=False)
    print(report.render())

    # 逐日细节：只看第一个账户，便于核查 T+1 与费用
    if only is not None:
        engine = runner.build_engine(start=start, end=end, restore=False)
        days = runner.signal_days(start, end)
        print()
        print(f"=== {only} 逐日明细（前 40 天）===")
        for day in days[:40]:
            result = engine.step(only, day)
            trades = ", ".join(
                f"{o.side} {o.code} {o.shares:.0f}@{o.price:.4f}" for o in result.orders
            )
            skipped = ", ".join(f"{o.code}:{o.rejected_reason[:18]}" for o in result.skipped)
            print(
                f"{day} [{result.regime:10s}] 权益 {result.equity:>9.2f} "
                f"回撤 {result.drawdown * 100:>6.2f}% | {trades or '无成交'}"
                + (f" | 跳过: {skipped}" if skipped else "")
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
