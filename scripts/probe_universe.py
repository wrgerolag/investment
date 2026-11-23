"""探测「自主选股选基」所需的标的池数据源是否可用。

需要三类数据：
  1. 全市场基金名录（用于按类型/规模/成立年限筛基金）
  2. ETF 名录（场内，可 T+1 交易，适合策略）
  3. 指数/行业名录（用于自主构建候选池）

只探测可用性，不写库。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

CANDIDATES: list[tuple[str, str, str]] = [
    # (akshare 函数名, 说明, 是否带参数)
    ("fund_name_em", "全市场基金名录", ""),
    ("fund_etf_category_sina", "ETF 分类名录（新浪）", "封闭式基金"),
    ("fund_etf_spot_em", "ETF 实时行情（东财，本机可能不通）", ""),
    ("fund_etf_fund_daily_em", "ETF 每日行情（东财）", ""),
    ("stock_zh_index_spot_sina", "指数实时行情（新浪）", ""),
    ("index_stock_cons_csindex", "中证指数成分股", ""),
    ("fund_open_fund_rank_em", "开放式基金排行（东财）", ""),
    ("fund_etf_hist_em", "ETF 历史（东财，本机可能不通）", ""),
]


def main() -> int:
    try:
        import akshare as ak
    except ImportError:
        print("未安装 akshare")
        return 1

    print(f"akshare {getattr(ak, '__version__', '?')}")
    print(f"{'函数':34s} {'结果':6s} 说明")
    print("-" * 104)

    available: list[str] = []
    for name, label, arg in CANDIDATES:
        func = getattr(ak, name, None)
        if func is None:
            print(f"{name:34s} {'缺失':6s} akshare 里没有这个函数")
            continue
        try:
            frame = func(arg) if arg else func()
            if frame is None or frame.empty:
                print(f"{name:34s} {'空':6s} {label}：0 行")
                continue
            print(f"{name:34s} {'成功':6s} {label}：{len(frame)} 行")
            print(f"{'':34s} {'':6s} 列：{list(frame.columns)[:8]}")
            first = frame.iloc[0].to_dict()
            print(f"{'':34s} {'':6s} 首行：{str(first)[:150]}")
            available.append(name)
        except Exception as exc:  # noqa: BLE001 - 探测就是要看失败
            print(f"{name:34s} {'失败':6s} {label}：{type(exc).__name__}: {str(exc)[:60]}")

    print()
    print(f"可用（{len(available)}）：{available}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
