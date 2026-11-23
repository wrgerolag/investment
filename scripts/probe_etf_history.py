"""探测 ETF 历史行情/净值的可用数据源。

背景：`fund_open_fund_rank_em`（排行）**不覆盖 ETF**，所以 universe 里
1683 只 ETF 全部没有区间收益，导致「商品」类筛不出候选（黄金 ETF 全在
ETF 表里），10% 的商品预算只能空置。

东财 push2his 系列在本机不通，所以要找别的路子。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

#: (函数名, 说明, 参数)
CANDIDATES: list[tuple[str, str, str]] = [
    ("fund_etf_hist_sina", "ETF 历史（新浪）", "sh518880"),
    ("fund_etf_hist_min_em", "ETF 分时（东财）", "518880"),
    ("fund_etf_spot_ths", "ETF 实时（同花顺）", ""),
    ("fund_etf_category_ths", "ETF 分类（同花顺）", ""),
    ("fund_etf_fund_info_em", "ETF 历史净值（东财）", "518880"),
    ("fund_open_fund_info_em", "开放式基金历史净值", "518880"),
    ("stock_zh_index_daily", "指数日线（新浪）", "sh000300"),
    ("stock_zh_a_daily", "A股日线（新浪）", "sh518880"),
]


def main() -> int:
    try:
        import akshare as ak
    except ImportError:
        print("未安装 akshare")
        return 1

    print(f"{'函数':30s} {'结果':6s} 说明")
    print("-" * 96)
    ok: list[str] = []
    for name, label, arg in CANDIDATES:
        func = getattr(ak, name, None)
        if func is None:
            print(f"{name:30s} {'缺失':6s} akshare 里没有")
            continue
        try:
            frame = func(arg) if arg else func()
            if frame is None or frame.empty:
                print(f"{name:30s} {'空':6s} {label}")
                continue
            cols = list(frame.columns)[:7]
            print(f"{name:30s} {'成功':6s} {label}：{len(frame)} 行")
            print(f"{'':30s} {'':6s} 列：{cols}")
            print(f"{'':30s} {'':6s} 尾行：{str(frame.iloc[-1].to_dict())[:120]}")
            ok.append(name)
        except Exception as exc:  # noqa: BLE001 - 探测就是要看失败
            print(f"{name:30s} {'失败':6s} {label}：{type(exc).__name__}: {str(exc)[:50]}")

    print()
    print(f"可用（{len(ok)}）：{ok}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
