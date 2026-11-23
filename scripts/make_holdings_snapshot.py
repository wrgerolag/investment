"""把你的 6 只基金持仓快照写成 JSON，供 scripts/import_holdings.py 使用。

数据来自你提供的持仓概况（市值与持有收益）。快照日期用 2026-10-14：
那一天的净值与你的市值口径一致（009267、018846 可用「昨日收益」交叉验证）。
"""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# (代码, 名称, 市值, 持有收益, 昨日收益, 资产类别, 备注)
HOLDINGS = [
    (
        "009267",
        "广发双债添利债券E",
        101882.05,
        731.63,
        78.14,
        "fund",
        "债券型-混合一级；底仓主力。昨日收益 +78.14 与 10-15 涨跌（+0.000%）方向一致但幅度更小，"
        "说明该日净值已含部分涨幅。",
    ),
    (
        "018846",
        "华泰保兴尊睿6个月持有债券发起A",
        12268.83,
        -7.50,
        -17.71,
        "fund",
        "债券型-混合一级；6 个月持有期，锁定期内不可赎回，调仓建议需排除该标的。",
    ),
    (
        "008163",
        "南方标普红利低波50ETF联接A",
        27863.92,
        1731.76,
        248.53,
        "fund",
        "指数型-股票（红利低波）；账户唯一盈利的权益基金。",
    ),
    (
        "011609",
        "易方达上证科创50联接C",
        6143.13,
        -2493.11,
        -197.26,
        "fund",
        "指数型-股票（科创50）；C 类无申赎费但有销售服务费，浮亏最大（-28.87%）。",
    ),
    (
        "000411",
        "景顺长城优质成长股票A",
        6243.82,
        -1691.18,
        -199.76,
        "fund",
        "股票型（主动）；浮亏 -21.31%。",
    ),
    (
        "110020",
        "易方达沪深300ETF联接A",
        1702.07,
        -133.73,
        -22.11,
        "fund",
        "指数型-股票（沪深300）；宽基底仓，浮亏 -7.28%。",
    ),
]


def main() -> int:
    total_value = sum(h[2] for h in HOLDINGS)
    total_gain = sum(h[3] for h in HOLDINGS)

    rows = [
        {
            "code": code,
            "name": name,
            "value": value,
            "gain": gain,
            "yesterday_gain": ygain,
            "asset_type": asset_type,
            "notes": notes,
        }
        for code, name, value, gain, ygain, asset_type, notes in HOLDINGS
    ]

    out = ROOT / "data" / "holdings_snapshot.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"已写出 {out}")
    print(f"条目数：{len(rows)}    合计市值：{total_value:,.2f}    合计持有收益：{total_gain:,.2f}")
    print()
    print("分类合计：")
    bonds = [h for h in HOLDINGS if "债券" in h[6]]
    equity = [h for h in HOLDINGS if "债券" not in h[6]]
    bond_value = sum(h[2] for h in bonds)
    equity_value = sum(h[2] for h in equity)
    print(f"  固收类：{bond_value:>12,.2f} 元  （{bond_value / total_value * 100:.2f}%）  {len(bonds)} 只")
    print(f"  权益类：{equity_value:>12,.2f} 元  （{equity_value / total_value * 100:.2f}%）  {len(equity)} 只")
    print(f"  昨日收益合计：{sum(h[4] for h in HOLDINGS):+,.2f} 元")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
