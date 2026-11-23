"""按基金名称查代码（用 AKShare 的全量基金名录做精确匹配）。

用法:
    python scripts/lookup_fund.py "广发双债添利债券E"
    python scripts/lookup_fund.py --grep 红利低波50
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def load_catalog() -> list[tuple[str, str, str]]:
    """返回 [(代码, 简称, 类型)]。"""
    from app.data.sources.akshare_source import AkshareSource

    source = AkshareSource()
    items = source.fetch_instruments("fund")
    # fetch_instruments 只带 code/name，类型需要另外取；这里从原始表再取一次
    catalog: list[tuple[str, str, str]] = []
    try:
        import akshare as ak

        frame = ak.fund_name_em()
        for record in frame.to_dict("records"):
            code = str(record.get("基金代码") or "").strip()
            name = str(record.get("基金简称") or "").strip()
            kind = str(record.get("基金类型") or "").strip()
            if code:
                catalog.append((code, name, kind))
    except Exception as exc:  # noqa: BLE001
        print(f"（基金类型获取失败，仅返回代码与名称：{exc}）")
        catalog = [(i.code, i.name, "") for i in items]
    return catalog


def main() -> int:
    parser = argparse.ArgumentParser(description="按名称查基金代码")
    parser.add_argument("name", nargs="?", default=None, help="要精确匹配的基金简称")
    parser.add_argument("--grep", default=None, help="模糊搜索关键词")
    args = parser.parse_args()

    catalog = load_catalog()
    print(f"基金名录共 {len(catalog)} 条")

    if args.grep:
        hits = [row for row in catalog if args.grep in row[1]]
        print(f"\n模糊匹配 {args.grep!r}：{len(hits)} 条")
        for code, name, kind in hits[:40]:
            print(f"  {code}  {name}  [{kind}]")
        return 0

    if not args.name:
        print("请给出基金名称或用 --grep 模糊搜索")
        return 1

    exact = [row for row in catalog if row[1] == args.name]
    if exact:
        print(f"\n精确匹配 {args.name!r}：")
        for code, name, kind in exact:
            print(f"  {code}  {name}  [{kind}]")
        return 0

    # 退化：去掉末尾类别字母后再比
    base = args.name.rstrip("ABCDEFGHIJKLMNOPQRSTUVWXYZ")
    loose = [row for row in catalog if row[1].startswith(base)]
    print(f"\n未精确匹配 {args.name!r}，前缀匹配 {base!r}：{len(loose)} 条")
    for code, name, kind in loose[:30]:
        print(f"  {code}  {name}  [{kind}]")
    return 0 if loose else 2


if __name__ == "__main__":
    raise SystemExit(main())
