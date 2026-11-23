"""验证 ETF 交易所前缀判定 + 新浪历史可取性。

新浪的 ETF 历史接口要 `sh518880` 这种带前缀的代码，而我们库里存的是
纯 6 位数字。所以需要一个可靠的"代码 -> 交易所"映射。

ETF 代码段（公开常识，非本项目私有约定）：
    51xxxx / 56xxxx / 58xxxx  -> 上交所（sh）
    15xxxx / 16xxxx           -> 深交所（sz）
本脚本用真实取数验证这套规则，而不是想当然。
"""

from __future__ import annotations

import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def exchange_of(code: str) -> str | None:
    """按代码段判断交易所前缀（sh/sz）。"""
    code = str(code).strip()
    if code.startswith(("51", "56", "58")):
        return "sh"
    if code.startswith(("15", "16")):
        return "sz"
    return None


def main() -> int:
    try:
        import akshare as ak
    except ImportError:
        print("未安装 akshare")
        return 1

    # 覆盖各类别的代表 ETF：黄金 / 债券 / 宽基 / 商品 / 深市创业板
    samples = [
        ("518880", "黄金ETF华安", "商品"),
        ("518800", "黄金ETF国泰", "商品"),
        ("159934", "黄金ETF易方达", "商品"),
        ("511010", "国债ETF国泰", "固收"),
        ("511260", "十年国债ETF", "固收"),
        ("510300", "沪深300ETF", "权益指数"),
        ("159915", "创业板ETF", "权益指数"),
        ("510500", "中证500ETF", "权益指数"),
    ]

    print(f"{'代码':8s} {'前缀':5s} {'名称':16s} {'类别':8s} {'行数':>6s} {'首日':12s} {'末日':12s} 近1年")
    print("-" * 96)
    ok = 0
    for code, name, category in samples:
        prefix = exchange_of(code)
        if prefix is None:
            print(f"{code:8s} {'未知':5s} {name:16s} {category:8s} 无法判定交易所，跳过")
            continue
        try:
            frame = ak.fund_etf_hist_sina(symbol=f"{prefix}{code}")
        except Exception as exc:  # noqa: BLE001
            print(f"{code:8s} {prefix:5s} {name:16s} {category:8s} 失败：{type(exc).__name__}")
            continue
        if frame is None or frame.empty:
            print(f"{code:8s} {prefix:5s} {name:16s} {category:8s} 空")
            continue

        frame = frame.sort_values("date")
        d0, d1 = frame["date"].iloc[0], frame["date"].iloc[-1]
        # 近 1 年收益（按自然年回看，不够就退化为全区间）
        cutoff = d1 - timedelta(days=365)
        window = frame[frame["date"] >= cutoff]
        ret_1y = (
            float(window["close"].iloc[-1]) / float(window["close"].iloc[0]) - 1.0
            if len(window) > 20
            else float("nan")
        )
        print(
            f"{code:8s} {prefix:5s} {name:16s} {category:8s} {len(frame):>6d} "
            f"{str(d0):12s} {str(d1):12s} {ret_1y:+.2%}"
        )
        ok += 1

    print()
    print(f"成功取到 {ok}/{len(samples)} 只 ETF 的历史")
    print(f"今天是 {date.today()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
