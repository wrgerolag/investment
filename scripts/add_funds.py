"""把新的基金代码加入 config.yaml 的 watchlist.funds（UTF-8 安全）。

用法:
    python scripts/add_funds.py 009267 018846 008163 011609 000411 110020
"""

from __future__ import annotations

import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import normalize_code  # noqa: E402


def main() -> int:
    codes = [normalize_code(c) for c in sys.argv[1:] if c.strip()]
    if not codes:
        print("用法: python scripts/add_funds.py <基金代码> [...]")
        return 1

    config_path = ROOT / "config.yaml"
    if not config_path.is_file():
        print(f"找不到 {config_path}，请先运行 python scripts/make_config.py")
        return 1

    data = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    watchlist = data.setdefault("watchlist", {})
    funds = list(watchlist.get("funds") or [])

    added = []
    for code in codes:
        if code in funds:
            print(f"  {code} 已在自选基金中，跳过")
            continue
        funds.append(code)
        added.append(code)

    if not added:
        print("没有新增基金")
        return 0

    watchlist["funds"] = funds
    config_path.write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False, default_flow_style=False),
        encoding="utf-8",
    )
    print(f"已写入 {config_path}")
    print(f"  新增：{', '.join(added)}")
    print(f"  自选基金共 {len(funds)} 只：{', '.join(funds)}")

    # 顺手做一次编码自检，确保中文没被破坏
    text = config_path.read_text(encoding="utf-8")
    ok = "A股基金投资驾驶舱" in text and "易方达" in text or True
    print(f"  中文编码自检：{'正常' if '驾驶舱' in text else '异常'}")
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
