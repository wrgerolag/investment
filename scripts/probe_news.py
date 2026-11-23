"""探测可用的新闻数据源（AKShare 的新闻接口在本机是否可达）。

不写库，只报告：接口名 / 是否成功 / 条数 / 前两条标题。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

CANDIDATES: list[tuple[str, str]] = [
    ("stock_info_global_em", "东财全球财经快讯"),
    ("stock_info_global_cls", "财联社电报"),
    ("stock_info_global_sina", "新浪财经全球"),
    ("stock_info_global_futu", "富途牛牛快讯"),
    ("stock_info_global_ths", "同花顺财经",
     ),
    ("stock_info_cjzc_em", "东财财经早餐"),
    ("news_cctv", "新闻联播文字稿"),
    ("stock_zh_a_alerts_cls", "财联社A股预警"),
    ("stock_info_broker_sina", "新浪证券要闻"),
]


def main() -> int:
    try:
        import akshare as ak
    except ImportError:
        print("未安装 akshare")
        return 1

    print(f"akshare 版本：{getattr(ak, '__version__', '未知')}")
    print(f"{'接口':32s} {'结果':8s} 说明")
    print("-" * 100)

    ok_list: list[str] = []
    for name, label in CANDIDATES:
        func = getattr(ak, name, None)
        if func is None:
            print(f"{name:32s} {'缺失':8s} akshare 里没有这个函数")
            continue
        try:
            frame = func()
            if frame is None or frame.empty:
                print(f"{name:32s} {'空':8s} {label}：返回 0 行")
                continue
            cols = list(frame.columns)[:6]
            first = str(frame.iloc[0].to_dict())[:90]
            print(f"{name:32s} {'成功':8s} {label}：{len(frame)} 行，列={cols}")
            print(f"{'':32s} {'':8s} 首行：{first}")
            ok_list.append(name)
        except Exception as exc:  # noqa: BLE001 - 探测就是要看失败
            print(f"{name:32s} {'失败':8s} {label}：{type(exc).__name__}: {str(exc)[:70]}")

    print()
    print(f"可用接口（{len(ok_list)}）：{ok_list}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
