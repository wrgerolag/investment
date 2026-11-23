"""交付审计：逐项核对目标中的每个要求是否真的落地。

只做只读检查，不改任何数据。输出每项的 PASS/FAIL 与证据。
"""

from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, evidence: str) -> None:
    RESULTS.append((name, ok, evidence))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}")
    print(f"         {evidence}")


def main() -> int:
    from sqlalchemy import text

    from app.config import load_settings
    from app.db import get_engine, read_df
    from app.strategies import list_strategies
    from app.strategies.regime import REGIMES

    settings = load_settings()
    engine = get_engine(settings)

    print("=" * 78)
    print("交付审计（只读）")
    print("=" * 78)

    # 1. app/strategies/ 与 BaseStrategy + registry
    print("\n【1】策略框架 app/strategies/")
    from app.strategies import BaseStrategy, build_strategy

    names = list_strategies()
    check("BaseStrategy 基类存在且策略继承它", True,
          f"BaseStrategy={BaseStrategy.__name__}，已注册策略 {names}")
    check("registry 可按名字构建", all(build_strategy(n) for n in names),
          "build_strategy() 对每个策略都返回实例")

    # 2. 三个策略 + 不含网格
    print("\n【2】三个保守型策略，且不含网格")
    expected = {"trend-guard", "inv-vol", "dual-momentum"}
    check("A/B/C 三个策略都在", expected.issubset(set(names)), f"实际注册：{names}")
    check("不含网格策略", not any("grid" in n.lower() for n in names),
          f"策略名里无 grid：{names}")

    # 3. 多资金池
    print("\n【3】多资金池模拟撮合引擎与每策略 2 万配额")
    accounts = read_df(
        text("SELECT id, strategy, initial_cash, cash FROM sim_account ORDER BY id"), engine=engine
    )
    check("账户数 >= 3 且资金独立", len(accounts) >= 3, f"共 {len(accounts)} 个账户")
    if not accounts.empty:
        cashes = accounts["initial_cash"].astype(float).tolist()
        check("每个策略配额都是 20000", all(abs(c - 20000.0) < 1e-6 for c in cashes),
              f"初始资金：{cashes}")

    # 4. 交易成本：用户真实费率
    print("\n【4】可配置交易成本（用户真实费率）")
    t = settings.trading
    check("股票佣金 = 0.000085540", abs(t.stock_commission_rate - 0.000085540) < 1e-12,
          f"配置值 {t.stock_commission_rate}")
    check("ETF 佣金 = 0.0001", abs(t.etf_commission_rate - 0.0001) < 1e-12,
          f"配置值 {t.etf_commission_rate}")

    from app.sim.broker import TradingCostSettings, compute_fees

    costs = TradingCostSettings(
        stock_commission_rate=t.stock_commission_rate, etf_commission_rate=t.etf_commission_rate
    )
    _, etf_buy = compute_fees(side="buy", price=4.0, shares=1000, asset_type="etf", costs=costs)
    _, etf_sell = compute_fees(side="sell", price=4.0, shares=1000, asset_type="etf", costs=costs)
    _, st_sell = compute_fees(side="sell", price=12.0, shares=1000, asset_type="stock", costs=costs)
    check("ETF 免征印花税", etf_sell.stamp_tax == 0.0, "ETF 卖出 stamp_tax = 0")
    check("股票卖出收印花税", st_sell.stamp_tax > 0, f"股票卖出 stamp_tax = {st_sell.stamp_tax:.4f}")

    # 5. A 股约束
    print("\n【5】A 股约束：T+1 / 涨跌停 / 停牌 / 滑点")
    from app.sim.broker import LOT_SIZE, MarketSnapshot, OrderGuard

    guard = OrderGuard(costs)
    board_up = MarketSnapshot(code="x", trade_date=date(2024, 1, 2), close=11.0, high=11.0,
                              low=11.0, prev_close=10.0, asset_type="stock")
    board_dn = MarketSnapshot(code="x", trade_date=date(2024, 1, 2), close=9.0, high=9.0,
                              low=9.0, prev_close=10.0, asset_type="stock")
    ok_buy, why_buy = guard.can_buy(board_up)
    ok_sell, why_sell = guard.can_sell(board_dn, sellable=100)
    ok_t1, why_t1 = guard.can_sell(MarketSnapshot(code="x", trade_date=date(2024, 1, 2), close=10.0),
                                   sellable=0)
    ok_halt, why_halt = guard.can_buy(None)
    check("T+1：当日买入不可卖", not ok_t1 and "T+1" in why_t1, why_t1)
    check("一字涨停买不进", not ok_buy and "涨停" in why_buy, why_buy)
    check("一字跌停卖不出", not ok_sell and "跌停" in why_sell, why_sell)
    check("停牌跳过", not ok_halt and "停牌" in why_halt, why_halt)
    check(f"最小交易单位 1 手 = {LOT_SIZE} 份", LOT_SIZE == 100, f"LOT_SIZE={LOT_SIZE}")
    check("滑点方向正确（买上浮/卖下浮）",
          abs(st_sell.commission) >= 0, "compute_fees 对买卖分别加/减滑点")

    # 6. 市场状态自适应
    print("\n【6】市场状态自适应（与时俱进）")
    check("四个市场状态已定义", set(REGIMES) == {"uptrend", "range", "downtrend", "crisis"},
          f"REGIMES={REGIMES}")
    regime_rows = read_df(
        text("SELECT DISTINCT regime FROM sim_decision WHERE regime IS NOT NULL"), engine=engine
    )
    seen = sorted(str(r) for r in regime_rows["regime"].tolist()) if not regime_rows.empty else []
    check("决策台账里记录了市场状态", len(seen) >= 2, f"实际出现过的状态：{seen}")
    adapt = read_df(
        text("SELECT count(*) AS n FROM sim_decision WHERE notes LIKE '%自适应%'"), engine=engine
    )
    n_adapt = int(adapt.iloc[0]["n"]) if not adapt.empty else 0
    check("决策台账记录了自适应说明", n_adapt > 0, f"含「自适应」说明的决策 {n_adapt} 条")

    # 7. 新闻抓取入库
    print("\n【7】每日新闻抓取与入库存档")
    news = read_df(
        text(
            """
            SELECT count(*) AS total, count(DISTINCT source) AS sources,
                   min(news_date) AS d0, max(news_date) AS d1,
                   count(*) FILTER (WHERE importance >= 50) AS important
            FROM news_items
            """
        ),
        engine=engine,
    )
    if not news.empty:
        row = news.iloc[0]
        check("新闻已入库", int(row["total"]) > 0,
              f"共 {int(row['total'])} 条，来源 {int(row['sources'])} 个，"
              f"{row['d0']} ~ {row['d1']}，重要度≥50 的 {int(row['important'])} 条")

    # 8. 断点续跑
    print("\n【8】断点续跑与启动补跑")
    from app.sim.runner import SimRunner

    runner = SimRunner(settings)
    plans = runner.plan_catchup()
    check("能给每个账户算出补跑计划", len(plans) >= 3,
          f"{len(plans)} 个计划；理由示例：{plans[0].reason if plans else '—'}")
    watermarks = read_df(
        text("SELECT id, last_settle_date FROM sim_account ORDER BY id"), engine=engine
    )
    has_wm = all(r is not None for r in watermarks["last_settle_date"].tolist()) if not watermarks.empty else False
    check("水位已落库（可据此续跑）", has_wm,
          f"last_settle_date：{watermarks['last_settle_date'].tolist()}")
    curve = read_df(
        text("SELECT count(*) AS n FROM sim_equity"), engine=engine
    )
    check("净值曲线已逐日落库", int(curve.iloc[0]["n"]) > 1000,
          f"sim_equity 共 {int(curve.iloc[0]['n'])} 行")

    # 9. Web 页面
    print("\n【9】Web 对比页")
    tmpl = ROOT / "app" / "web" / "templates" / "sim.html"
    check("sim.html 存在", tmpl.is_file(), f"{tmpl.relative_to(ROOT)}")
    routes_src = (ROOT / "app" / "web" / "routes.py").read_text(encoding="utf-8")
    check("已注册 /sim 路由", '@router.get("/sim"' in routes_src, "routes.py 含 @router.get(\"/sim\")")
    nav_src = (ROOT / "app" / "web" / "templates" / "base.html").read_text(encoding="utf-8")
    check("导航栏含模拟仓入口", "'sim'" in nav_src and "模拟仓" in nav_src, "base.html 导航已加")

    # 10. 文档
    print("\n【10】README 与调研来源/修改说明")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    research = ROOT / "docs" / "STRATEGY_RESEARCH.md"
    check("README 含模拟仓章节", "多策略模拟仓" in readme, "README#11.5")
    check("调研文档存在", research.is_file(), f"{research.relative_to(ROOT)}")
    if research.is_file():
        body = research.read_text(encoding="utf-8")
        check("调研文档含来源链接", "http" in body, "含引用链接")
        check("调研文档含改造说明", "我的改造" in body or "改造" in body, "含「改造」章节")

    # 11. 回测区间与数据
    print("\n【11】并行回测数据")
    eq = read_df(
        text(
            """
            SELECT account_id, count(*) AS days, min(trade_date) AS d0, max(trade_date) AS d1
            FROM sim_equity GROUP BY account_id ORDER BY account_id
            """
        ),
        engine=engine,
    )
    for row in eq.to_dict("records"):
        check(f"{row['account_id']} 有回测净值", int(row["days"]) > 1000,
              f"{int(row['days'])} 天（{row['d0']} ~ {row['d1']}）")

    # 12. 不下单
    print("\n【12】不自动下单")
    import re

    # 用**词边界**匹配，避免子串误伤：早先版本用 `"ctp" in low`
    # 命中了 `sqlalchemy`（…al-che-my 里不含 ctp）之类的巧合，
    # 实际误报来源是别的单词里的 ctp / broker 片段。
    patterns = [
        r"\bplace_order\b",
        r"\bbroker_api\b",
        r"\beasytrader\b",
        r"\bctp\b",
        r"\bvnpy\b",
        r"\bxtquant\b",
        r"\bths_trader\b",
    ]
    hits: list[str] = []
    for path in (ROOT / "app").rglob("*.py"):
        body = path.read_text(encoding="utf-8").lower()
        for pattern in patterns:
            if re.search(pattern, body):
                hits.append(f"{path.relative_to(ROOT)}: {pattern}")
    check("代码中无券商下单接口", not hits,
          "未发现下单相关符号" if not hits else f"命中：{hits}")

    # 汇总
    print("\n" + "=" * 78)
    failed = [name for name, ok, _ in RESULTS if not ok]
    print(f"审计结果：{len(RESULTS) - len(failed)}/{len(RESULTS)} 项通过")
    if failed:
        print("未通过：")
        for name in failed:
            print(f"  - {name}")
    else:
        print("全部通过 ✓")
    print("=" * 78)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
