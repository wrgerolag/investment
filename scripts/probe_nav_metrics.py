"""验证 NAV 精算：ETF 用日线回退、场外基金用净值。

任务 3 的目标是"商品类候选也走 NAV 精算"。
商品候选里既有场内 ETF（有 daily_bars）也有场外联接基金（要联网补净值），
本脚本分别验证两条路径，避免只看一边就宣布完成。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.analysis.screener import Candidate, InstrumentScreener, ScreenSettings  # noqa: E402
from app.config import load_settings  # noqa: E402


def main() -> int:
    settings = load_settings()
    screener = InstrumentScreener(settings, ScreenSettings())

    print("== 1) 价格回退：已补数的 ETF 能否算出风险指标 ==")
    # 昨天补过日线的 3 只黄金 ETF + 2 只国债 ETF
    for code, name in [
        ("518880", "黄金ETF华安"),
        ("518800", "黄金ETF国泰"),
        ("159934", "黄金ETF易方达"),
        ("511010", "国债ETF国泰"),
        ("510300", "沪深300ETF"),
    ]:
        series = screener._nav_series(code)
        if series is None or len(series) < screener.screen.min_nav_days:
            print(f"  {code} {name:14s} 序列不足：{0 if series is None else len(series)} 天")
            continue
        from app.analysis.fund import fund_metrics

        # 注意：fund_metrics 返回 **dict**，必须用 [] / .get()。
        # 我第一版这里也写成了 getattr，结果指标全打印 0——
        # 正好证明了这个坑有多容易踩（screener 里也踩了同一个）。
        m = fund_metrics(series)
        dd = m.get("max_drawdown")
        print(
            f"  {code} {name:14s} {len(series):5d} 天  "
            f"年化 {m.get('annual_return', 0):+7.2%}  "
            f"回撤 {-abs(dd) if dd is not None else 0:+7.2%}  "
            f"波动 {m.get('volatility', 0):7.2%}  "
            f"夏普 {m.get('sharpe', 0):+5.2f}"
        )

    print()
    print("== 2) 场外基金：库里已有的净值能否算 ==")
    for code, name in [
        ("009267", "广发双债添利债券E"),
        ("008163", "南方标普红利低波50ETF联接A"),
        ("018846", "华泰保兴尊睿6个月持有债券"),
    ]:
        series = screener._nav_series(code)
        if series is None or len(series) < screener.screen.min_nav_days:
            print(f"  {code} {name:22s} 序列不足")
            continue
        from app.analysis.fund import fund_metrics

        m = fund_metrics(series)
        dd = m.get("max_drawdown")
        print(
            f"  {code} {name:22s} {len(series):5d} 天  "
            f"回撤 {-abs(dd) if dd is not None else 0:+7.2%}  "
            f"夏普 {m.get('sharpe', 0):+5.2f}"
        )

    print()
    print("== 3) 风险闸门：会剔除哪些 ==")
    for code, name in [("518880", "黄金ETF华安"), ("510300", "沪深300ETF")]:
        cand = Candidate(code=code, name=name, asset_type="etf", category="商品")
        series = screener._nav_series(code)
        if series is None:
            continue
        from app.analysis.fund import fund_metrics

        m = fund_metrics(series)
        dd = m.get("max_drawdown")
        cand.nav_days = len(series)
        cand.annual_return = m.get("annual_return")
        cand.max_drawdown = -abs(dd) if dd is not None else None
        cand.volatility = m.get("volatility")
        cand.sharpe = m.get("sharpe")
        passed = screener._passes_risk_gate(cand)
        print(
            f"  {code} {name:14s} 通过={passed}  "
            f"回撤 {cand.max_drawdown:+7.2%} 波动 {cand.volatility:7.2%} 夏普 {cand.sharpe:+5.2f}"
        )
        for risk in cand.risks:
            print(f"      ⚠ {risk}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
